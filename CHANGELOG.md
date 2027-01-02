# Changelog

All notable changes to this project will be documented in this file.

The format is based on the '[Keep a Changelog](https://keepachangelog.com/en/1.0.0/)',
and this project adheres to [semantic versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- Add `--worker` to `scripts/start.sh`, running the Celery worker and beat beside the server, where emails, the outbox and the schedule did nothing on a development machine
- Add `language` to `POST /devices`, kept on the device's row, so a notification can be written in the language the app is shown in
- Add `SERVE_DOCUMENTATION`, serving `/try`, `/documentation` and the schema outside the `local` environment too, off by default, and answer all three only to `ADMIN_ALLOWED_NETWORKS` in every environment, so the open internet gets the same 404 as an unknown path
- Add `TERMS_OF_SERVICE_URL` and `PRIVACY_POLICY_URL`, linked from the interactive docs and the `termsOfService` field of the schema when set, and left out when empty
- Open the interactive docs on three steps, register, press Authorize, then try the rest, and pre-fill the register body with a real example instead of `"string"` and an age flag that was refused
- Add `LOGIN_MAX_ATTEMPTS_PER_ACCOUNT`, `LOGIN_MAX_ATTEMPTS_PER_ACCOUNT_AND_ADDRESS` and `LOGIN_ATTEMPT_WINDOW`, counting login attempts per account before the password is checked and answering 429 past the limit, where the per-IP limit alone let one password be guessed from many addresses, and a lower limit per account and address so one source cannot lock the owner out
- Redirect `/` to `/try` in the `local` environment, where a bare 404 gave a new developer nothing to go on
- Add `scripts/rollback.sh`, running the images of an earlier release on the server again, with `deploy.sh` keeping the last three healthy releases in `.releases` through `scripts/releases.sh`
- Add `scripts/logs.sh`, reading the logs of the stack on the server, one service or all, optionally following
- Add `scripts/env.sh`, listing the names of the server's settings, reading one, or setting one from standard input and bringing the stack up again, through `scripts/environment.sh`
- Add `include_deploy_workflow`, a `.github/workflows/deploy.yml` that runs `deploy.sh` from a `production` environment on every merge to `main`
- Start `rabbitmq` in `scripts/start.sh`, refusing to start without `RABBITMQ_PASSWORD` or the CA certificate, then wait for the broker to be healthy and check its AMQPS listener with a verified TLS handshake
- Add `WS_MAX_CONNECTIONS_PER_USER`, `WS_MAX_CONNECTIONS_TOTAL`, `WS_MAX_ADMIN_CONNECTIONS`, `WS_MAX_LIFETIME_SECONDS` and `WS_MAX_MESSAGE_BYTES`, capping `WebSocket` connections per user and per worker, closing them after a lifetime and limiting message size
- Add `RATE_LIMIT_GLOBAL_ENABLED`, `RATE_LIMIT_GLOBAL_ANONYMOUS_PER_MINUTE`, `RATE_LIMIT_GLOBAL_AUTHENTICATED_PER_MINUTE` and `RATE_LIMIT_GLOBAL_API_KEY_PER_MINUTE`, a per-client rate limit in front of every route, by IP for anonymous callers and by user for a valid access token
- Add `ABUSE_FAILURE_THRESHOLD`, `ABUSE_FAILURE_WINDOW_SECONDS` and `ABUSE_BLOCK_SECONDS`, blocking an IP that triggers too many 404, 405 or 422 responses within the window
- Add `TRAEFIK_RATE_LIMIT_AVERAGE`, `TRAEFIK_RATE_LIMIT_BURST` and `TRAEFIK_RATE_LIMIT_IP_DEPTH`, a `Traefik` edge rate limit on the app router, with a separate unlimited router for the health probes
- Add `APP_LINK_PATHS`, the link paths the native apps open instead of the browser, claimed in `apple-app-site-association` and `assetlinks.json`
- Add `include_tiles`, serving `OpenFreeMap` vector tiles under `/tiles/` on the API's domain through a caching proxy, so phones never reach the tile provider, with the tileset's `TileJSON` at `/tiles/planet`, set with `TILE_UPSTREAM`
- Add `PRODUCT_NAME`, the name users see in mail subjects and bodies and in authenticator apps, defaulting to `PROJECT_NAME`, which keeps naming the service in logs and the API documentation
- Add `include_website`, serving `website/` from a read-only `nginx` behind `Traefik` on the API's domain, on every path the API does not take
- Lay every email out through `templates/email/base.html`, so a project restyles its mail in one file, and keep paragraphs and link addresses in the plain text part
- Add `scripts/deploy.sh`, deploying the project to a server over SSH with its production settings, building and starting it there, and waiting until it is healthy, with a `Let's Encrypt` certificate when given a domain
- Issue a `Let's Encrypt` certificate for `APP_DOMAIN` when `TRAEFIK_CERTIFICATE_RESOLVER` is `le`, and watch a rootless `Docker` socket set in `DOCKER_SOCKET`
- Export every row of every table pointing at the account, without its credential columns, and fail a test until a new column pointing at the account is classified exported or withheld in `app/core/personal_data.py` or the project's own `personal_data_project.py`
- Route `/api/` and `/.well-known/` on `APP_DOMAIN` to the app when `Traefik` is included, and nothing else, so `/admin` and `/try` never reach the proxy
- Serve `/.well-known/apple-app-site-association` and `assetlinks.json` from `APPLE_APP_IDS`, `ANDROID_APP_PACKAGE` and `ANDROID_CERT_FINGERPRINTS`, so the native apps can use the domain's passkeys
- Answer `/admin` only to `ADMIN_ALLOWED_NETWORKS`, private ranges by default, `Tailscale` included, so the open internet gets the same 404 as an unknown path
- Add multi-tenancy with automatic tenant filtering and a `Tenant` model
- Add `deploy/cloud-init.yaml`, first-boot hardening for a Debian server: a key-only `deploy` user, no root or password SSH, `ufw` open to SSH and HTTP(S), `fail2ban` on SSH, unattended security updates, and Docker
- Add TOTP two-factor authentication with single-use recovery codes
- Add WebAuthn credential registration and assertion
- Add Google OAuth sign-in and an `OAuthAccount` model
- Add passwordless authentication via magic links
- Add password reset and email verification flows
- Add GDPR endpoints for data export and right-to-erasure
- Add append-only consent records, with the document version each answer was given for
- Add field-level encryption for user PII, with searchable blind-index hashes
- Add file storage with S3-compatible backends and optional MinIO
- Add per-tenant file deduplication keyed on content hash
- Add `MINIMUM_CLIENT_VERSION`, answering 426 to API clients whose `X-Client-Version` is older
- Add `MINIMUM_AGE`, refusing registration that does not confirm it and keeping the confirmation as a `minimum_age` consent record, an account opened through Google has no such record until the client asks and records it through `/consents`
- Add `RELEASE`, the commit an image is built from, reported by `/health` and the OpenAPI document and attached to Sentry events, in place of a hard-coded `1.0.0`
- Add the outbox pattern for transactional event publishing
- Add a graveyard table retaining soft-deleted records
- Add search infrastructure with `pg_trgm` and `unaccent` trigram indexes
- Add Greeklish transliteration for search
- Add a Redis-backed JWT blacklist for token revocation
- Add API keys with scopes, expiry, and usage tracking
- Add phone numbers to `User`, with normalization and validation
- Add a `UserRole` enum on `User`, replacing `is_superuser`
- Add pagination headers and a shared pagination helper
- Add a multi-database engine option and a Copier question for extra databases
- Add `scripts/synchronize.sh` for pulling template updates into generated projects
- Add `scripts/offsite_backup.sh`, encrypted off-box backups of the database and the storage volume through restic, with a nightly systemd timer in `deploy/`
- Add `scripts/restore.sh`, which pulls a snapshot back into a new database beside the live one, so a restore can be rehearsed
- Add nested-repository support, moving CI into the parent repo's workflows
- Add compound and performance indexes across the schema
- Add `AGENTS.md` documenting the template's conventions
- Add `has_password` to the user responses, false for an account made by a social sign in, and `sign_in_providers` to `GET` and `PATCH /users/me`, its linked social providers in order

### Changed

- Give `_apply_tenant_filter()` and `_apply_soft_delete_filter()` the type of the query they are handed, where they returned `Any`, so the type checker follows a query through them, and an override keeps the same signature
- Query through the `AsyncSession` of `SQLModel` and its `exec()`, and import from `sqlmodel` every name it exports, so a project that overrides a base repository method with a `select()` from `sqlalchemy` must take it from `sqlmodel`, or `exec()` returns rows in place of models
- Stop storing the address a provider returns and drop `oauth_accounts.provider_email` through migration `20270102004924188`, a plain-text copy nothing read, so drop it from any query of your own first, and expect a sign-in through a provider to fail on containers of the earlier release between the migration and their replacement
- Drop four indexes another one covers, `user_id` of `oauth_accounts`, `notification_preferences` and `device_tokens`, and `provider` of `oauth_accounts`
- Remove the `pyotp` dependency and compute TOTP codes in `app/core/security.py` with the standard library, the same codes, secrets and `otpauth://` URIs as before, so enrolled authenticators keep working, and add `generate_totp_code` for tests that need the current code
- Install `fastapi` with `uvicorn[standard]`, `python-multipart` and the two `OpenTelemetry` packages it traces through, in place of its `standard` extra, leaving out `fastapi-cli`, `fastapi-cloud-cli` and the terminal libraries they pulled in, and serve the app with `uvicorn` in `start.sh` and the `Dockerfile`
- Install `uvicorn` with `websockets`, `uvloop` and `httptools` in place of its `standard` extra, moving `watchfiles`, which only `--reload` uses, to the `dev` extra and leaving out `pyyaml`, so neither is in a production image
- Remove `app/backend_pre_start.py` and the direct `tenacity` dependency, nothing ran the script
- Update `SQLModel` to 0.0.69, which needs Pydantic 2.13 or newer and drops `from_orm()`, `parse_obj()`, and the `const` and `unique_items` arguments of `Field()`, none of them used here
- Update `FastAPI` to 0.168.3, `SQLModel` to 0.0.51 and `Typer` to 0.29.4, and store every timestamp column as `timestamptz` through migration `20261218153507973`, since `SQLModel` now refuses a naive `datetime` on write, so API responses carry a UTC offset on every stored time and a project's own naive `timestamp` columns need the same migration
- Remove `ORJSONResponse` and the `orjson` dependency, deprecated in `FastAPI`, which now serializes declared response types through `Pydantic`
- Update `sentry-sdk` to 3, whose `sentry_sdk.init` rejects the `enable_tracing` and `send_default_pii` options, and set its `data_collection` so the request data and traces Sentry receives carry no client IPs, cookies, request bodies, query strings, database or Redis values, task arguments or AI prompts, and keep it from sending every log line as a Sentry log, which 3 does by default and which carried the client IP of `auth_rate_limit_exceeded`, while an ERROR line still opens an issue as it did in 2
- Keep the superuser second factor rule in `app/core/second_factor.py`, so a project that needs the same rule elsewhere calls `lacks_required_second_factor` instead of copying the environment and `is_2fa_enabled` check
- Remove `app/core/circuit_breaker.py` and the `pybreaker` dependency, nothing in the template used them
- Require two-factor authentication for superuser API and `WebSocket` routes outside `local`, as `/admin` already did, so a password alone no longer opens them
- Scope anonymous idempotency keys by a keyed digest of the request body as well as the client address, and skip deduplication for anonymous bodies over 64 KiB, so people behind one IP sharing a guessable key never replay each other's cached login tokens
- Include soft-deleted rows in the personal data export, marked by their own `deleted_at`
- Keep the application code in the image root-owned, as the `Dockerfile` comment already said, and depend on `bcrypt` directly instead of the unused `pwdlib`
- Run `GlitchTip` 6 as one all-in-one container of about 200 MiB instead of a web and worker pair of about 1.2 GiB, and add `EMAIL_URL` and `GLITCHTIP_DOMAIN`, which it requires, an existing `GlitchTip` 4 database must first be migrated by a `5.x` image and `PostgreSQL` restarted for `max_locks_per_transaction`
- Note in `README.md` that the bundled `GlitchTip` 6.2.6 drops the traces `sentry-sdk` 3 sends, errors still reach it
- Rename `GlitchTip`'s `REDIS_URL` to `VALKEY_URL`, the name `GlitchTip` 6 documents, `setup.sh` adds it to an existing `.env` with the current Redis password, and the old `REDIS_URL` line is no longer read and can be removed
- Keep a changed email address in `pending_email` and mail the link to it, for self and admin updates, so the account keeps its proven address until the link is opened, and drop a change still waiting on a password change or reset
- Require a fresh proof, a `password`, a `totp_code` or a recent `auth_time`, for 2FA enrollment and confirmation, passkey registration and `DELETE /users/me`, answering 401 with the `REAUTH_REQUIRED` code when it is missing
- Keep one live email token per user and purpose, purge them on a password change or once an email change completes, and check password strength before a reset token is used up
- Accept a `WebSocket` handshake before refusing it with a 1008 close, and refuse a connection over a cap with a 1013 close, so clients see a real close code instead of an HTTP 403
- Release the database session before the `WebSocket` loop starts
- Revalidate the platform admin every 30 seconds on `/ws/metrics`
- Count an `X-API-Key` caller under the client IP as well as its key, so rotating random keys cannot skip the per-IP limit and the abuse block
- Pin the containers repo to the loopback bind and rate limit merges
- Run a generated project's CI on pull requests only, plus by hand, a push to `main` repeated the run its pull request had just passed and doubled the minutes a private repository pays for
- Stop eager-loading collection relationships, `User` and `Tenant` collections are `lazy="raise"` so one user fetch runs 2 statements instead of 5, and no longer pulls every API key in the tenant on every authenticated request
- Move settings-driven database pool and Celery tuning into `settings.py`
- Standardize on whole-word names across the codebase, no abbreviations
- Standardize SQLModel imports to one symbol per line
- Standardize audit log error handling
- Offload blocking bcrypt hashing and storage I/O off the event loop
- Reduce graveyard retention
- Give Celery tasks pooled database connections
- Improve outbox and audit log query efficiency
- Pin the containers repo and supply-chain dependencies to fixed commits
- Run `ruff` and `mypy` as local pre-commit hooks against the project's own environment
- Upgrade to the latest FastAPI and align the Docker base image with the project's Python version
- Answer a wrong authenticator code on `DELETE /auth/2fa/disable` with the `CODE_WRONG` code in the 400 detail, keeping the plain message for a secret it cannot read

### Fixed

- Answer 401 instead of 403 or 404 to an expired, revoked or unknown access token, where a client renewing its token on a 401 never did and stayed locked out after `ACCESS_TOKEN_EXPIRE_MINUTES`
- Read every queue a task is routed to from the worker, where the deployed one read only the default queue, so emails, the outbox, cache warming and the cleanups were queued and never run
- Free the email of a deleted account, the slug of a deleted tenant and the name of a deleted flag, which the lookups already called free while the plain unique constraints failed the insert, by counting live rows only
- Keep the username of a deleted account reserved, where somebody else could take it and pass as the person who left, by counting deleted rows in its unique index and keeping a hash of it in `erased_username_hash` when the owner erases the account. Accounts erased earlier left no trace, so their usernames stay free
- Keep handles unique on `username_normalized`, where two spellings of one handle claimed at the same moment both landed
- Keep the seed from failing, and from bringing a deleted superuser back, when `FIRST_SUPERUSER_EMAIL` is on more than one row
- Check the outbox status and retry count, and the file size and reference count, in the database, where only the code did
- Build a WebP's thumbnail as WebP, it was PNG bytes stored as `image/webp`
- Dump and migrate `POSTGRESQL_ADDITIONAL_DATABASE` in `deploy.sh`, and dump it in the nightly backup, where both covered the main database only, and stop `restore.sh` from picking the dump of a database whose name starts with the main one's
- Add `--seed` to `deploy.sh`, creating the system tenant and the first superuser on a first deploy, where a server came up with neither and nobody could sign in to `/admin`
- Read dates in UTC on every database connection, where a server or role set to another time zone grouped a late evening row into the next day
- Keep the loggers of a process that runs the migrations, where Alembic switched off every one made before it, so the test suite failed on its log lines depending on the order it ran in
- Dump the database and apply the migrations in `deploy.sh` before the new containers start, where a deploy never ran them and started new code on the old schema
- Log from INFO up, as JSON, when `setup_logging()` gets an unknown level, where the warning about it left Python's default handler in place, so INFO lines were dropped and every other line printed to stderr behind a plain-text prefix
- Log an additional database the app cannot reach at startup as a warning, as `init_db()` documents, where it logged an error that sent Sentry an event on every start until that database was provisioned
- Report a main database that is down as the app starts to Sentry once, with the exception and its stack trace, where it sent two events with neither
- Print the lines `Celery` and other libraries log as JSON in staging and production, with the fields of the app's own lines, where they printed as plain text and a traceback spread over many lines
- Stop tracing the outbox poll and the health probes, which sent Sentry about 8,600 and 2,900 traces a day with nothing new in them, while a failure in either still reaches Sentry as an event
- Stop the cache, cleanup, email and outbox tasks logging an error before they re-raise it, which reported each failed task to Sentry a second time, or once more per try for an email task that retries
- Group a logged error in Sentry by its logger and event name, where grouping by the whole JSON line, whose timestamp and correlation ID change on every line, could split repeats of one error into many issues
- Turn `MINIMUM_AGE` off in the tests unless a test sets it, where a value in a local `.env` refused the registration in every test that signs somebody up while CI passed
- Start Sentry in the `Celery` worker and beat, which reported nothing, so a failed task reports its exception with its stack trace and without its arguments, and keep the generic `task_failed_permanently` line from reporting it a second time
- Set up the app's logging in the `Celery` worker and beat, whose lines skipped the standard library, printed as console text in production and never reached Sentry
- Type the `redis` 8 replies and the values `mypy` 2.5 reads as `Any`, which failed the `mypy` step of a new project's CI
- Add the four `webauthn_credentials` indexes its model declares, whose absence failed the `alembic check` step of every new project's CI, and run `alembic check` in the test suite so a missing index fails the template's own CI
- Test the migration that rehashes `users.email_hash`, against rows in one case, a pair of one mailbox and a lowercase row that already holds the hash
- Hash email addresses without regard to letter case, where `Alex@Example.com` registered a second account next to `alex@example.com`, and keep matching rows written before, and rehash the rows written before with a migration, where a pair that was already two accounts keeps both, the older winning a lookup
- Reject text that is only whitespace in `TextString` fields, where a name of spaces was stored as a value that renders as nothing, except a blank name from Apple, which is read as no name
- Say in the Authorize dialog that the username is the email and that `client_id` and `client_secret` stay empty, keep the sign-in across a reload of the docs page, and collapse the endpoint groups
- Seed the initial data in `scripts/start.sh` after the migrations, where a database that `setup.sh` never seeded had no system tenant and the first registration failed with a 500
- Name `is_minimum_age_confirmed` and the age in the registration refusal, and say how long to wait in the 429 message, where the wait was only in the `Retry-After` header
- Put `X-Request-ID` on the 500 response, which is built outside the request ID middleware and carried nothing to find its log line by
- Skip the anonymous idempotency deduplication for a request with no `Content-Length`, where a chunked body slipped past the size cap
- Reject a NUL character in the register, profile and Apple sign-in text fields with a 422 instead of a 500
- Stop `TOTP` and password proof attempts from extending their own lockout window, which let anyone with the password keep the owner's second factor locked
- Strip control characters from the download filename header and percent-encode the device token in the `APNs` request path
- Warn when `setup.sh` cannot install the dev dependencies, and correct the docs that disagreed with it and with the pre-commit hooks
- Hide the raw-SQL full-text indexes, `*_fts`, from `alembic check` in `migrations/env.py`, only `*_trgm` was hidden, so the check failed in every generated project's CI
- Mount the `RabbitMQ` CA into `app`, `celery-worker` and `celery-beat` with the long volume syntax and `create_host_path: false`, a missing certificate now fails the start instead of `Docker` creating a root-owned directory at the path
- Keep the `RabbitMQ` CA private key, `ca_key.pem`, off the server in `scripts/deploy.sh`, never sent and removed from a server a past deploy copied it to, it only signs certificates on the machine that ran setup
- Generate only the `RabbitMQ` certificates when `setup.sh` finds the CA missing, with `scripts/assemble.py --certificates-only`, the full run copied every service directory over local edits, and stop with an error when the CA path is a directory a compose run created
- Scan markdown files for inline conflict markers in `synchronize.sh`, an `AGENTS.md` conflict slipped through the scan
- Add every setting `.env.example` has and `.env` lacks when `setup.sh` runs, so a setting a template update requires, such as `APP_DOMAIN`, no longer stops `docker compose` on a machine set up before it existed
- Keep the name and project in `welcome.html`, which generating a project rendered away
- Refuse to start a deployed environment whose `SMTP_HOST` is `localhost`, a loopback address or `mailpit`, where every email was reported sent and never arrived
- Leave `Mailpit`, `pgAdmin` and `Redis Commander` off the server in `scripts/deploy.sh`, they ran in production and their settings were required there
- Write the generated `Traefik` dashboard password to `.env` only, `assemble.py` also wrote it into the committed `.env.example` whenever `.env` existed
- Ignore `Traefik`'s `acme.json`, which holds the `Let's Encrypt` private keys
- Answer HTTPS on an IP address deployed by `scripts/deploy.sh`, which the strict SNI TLS options turned away with 421, and wait for it to report ready like a domain
- Run the nightly off-box backup as a user unit of the login user from `~/<project>`, where `scripts/deploy.sh` puts the project, so it reaches a rootless `Docker`
- Run Docker rootless as a `deploy` user without sudo in `deploy/cloud-init.yaml`, with a separate `admin` user for sudo, so breaking out of a container no longer lands in root
- Run the `Celery` worker and beat containers healthy, the worker answering a ping rather than the API check it inherited, and reach the broker over TLS from every container with its CA mounted where `SSL_CERTIFICATE_PATH` points
- Pin `assemble.py` to a `containers` commit that has `SeaweedFS`, a project assembled without a local checkout beside it skipped object storage, and whose `Traefik` redirects plain HTTP to HTTPS instead of answering 404
- Let `backup.sh` dump a database on any `POSTGRESQL_PORT`, the server listens on it inside the container too and the dump went to 5432, and fall back to a local `pg_dump` when the container is down rather than failing on it
- Erase more on `DELETE /users/me`: clear the username and avatar, delete every file the account uploaded along with its stored bytes, drop the email from the account's audit entries, and stop writing it into the deletion entry, all of which outlived the account before
- Pin Python 3.14 in `.python-version`, `requires-python = ">=3.14"` let `uv` pick 3.15 once it shipped, and `psycopg-binary` has no 3.15 wheel yet, so `uv sync` failed on every fresh runner while the Docker image stayed on 3.14
- Match any of a list of values in `BaseRepository.list(filters=...)` with `IN` instead of `==`, a list was compared as one value, which Postgres rejects outright with `cannot cast type uuid[] to uuid` rather than returning nothing, so filtering by a set of ids failed the query and every caller that needed one had to bypass the method
- Gate `celery-redbeat` on `include_redbeat` instead of installing it in every project, importing it registers a `beat_init` handler that reads `scheduler.lock_key`, which only `RedBeatScheduler` has, so beat on the default scheduler logged a swallowed `AttributeError` on every start while advertising a distributed lock it never took
- Document the outbox as at-least-once rather than exactly-once, the dispatcher publishes to the broker before committing the row that records it, so an interrupted worker republishes, and the batch commit means the replay unit is the whole batch, consumers have to be idempotent
- Keep the connection parameters when `initial_data` reconnects to the `postgres` database for Metabase provisioning, it derived that URL by slicing at the last `/`, which dropped the whole query string, so a deployment with `POSTGRESQL_SSL_MODE` set connected in plaintext and one with a `sslrootcert` path never switched database at all
- Drop the dead `create_type=False` keyword from the `userrole` migration, it belongs to `postgresql.ENUM` and the generic `sa.Enum` swallowed it without setting an attribute, a dialect option or a warning, so it read as a deliberate guard while doing nothing
- Write secrets into `.env` literally instead of through a `sed` replacement, `sed` expands a bare `&` to the whole match and treats the delimiter as end of expression, so an externally supplied `SMTP_PASSWORD` of `p&ss|word` was stored as `pSMTP_PASSWORD=your-smtp-passwordss` with `sed` exiting 0
- Exclude `migrations/versions` from `ruff` and `mypy` rather than the `alembic/versions` path the template stopped using, the stale pattern matched nothing so `ruff check .` reported 86 errors in `Alembic`-generated revisions nobody edits
- Report what a template sync actually changed, `synchronize.sh` branched on `git diff --stat`, which exits 0 either way, so it never reached its own "up to date" message and told the user to review and commit an empty diff, and `git diff` never saw the new files a template update mostly consists of
- Stop `copier copy` failing at its very last step when the template remote is unreachable, the version-recording task indexed straight into an empty `git ls-remote` result and the `IndexError` aborted an otherwise complete generation, it now keeps the placeholder and says so
- Pin every `GitHub Actions` reference to a commit SHA in both the template's own workflow and the generated one, a tag can be repointed by whoever owns the action, so a compromised or simply retagged upstream would run in CI with its `GITHUB_TOKEN` without anything changing here
- Make `FeatureFlagRepository.list_active` return every flag, it asked for `limit=1000` which `BaseRepository.list` clamps to a hundred, so it returned the first hundred and presented them as all of them
- Remove the unregistered `TenantContextMiddleware` duplicate from `app/core/tenant.py`, the middleware that actually runs is the one in `main.py`
- Fail open when `Redis` is unavailable to the rate limiter, it had no error handling at all while running on every authenticated request, so a `Redis` blip surfaced as a `500` across the whole API, and revocation already fails open for the same reason
- Rotate refresh tokens atomically, the blacklist was checked and then written as two separate steps with the whole token mint in between, so two requests carrying the same refresh token both passed the check and both walked away with a fresh pair, and the reuse the blacklist exists to catch went unnoticed
- Exclude the `slow` markers from a generated project's CI, matching the template's own, they drive real processes and the assembled compose stack that the workflow never stands up, so a new project's first push went red on `test_core_compose_services_running` before its author had written any code
- Create `.env` and the reconstructed `.copier/.answers.yml` with mode `600`, `cp` and `cat >` left both world-readable under the default umask while they hold the JWT signing key, the `Fernet` key and every service password, and `.env` kept those permissions for the life of the project
- Point the container `HEALTHCHECK` at `/ready` instead of `/live`, Docker's health status is what `depends_on: service_healthy` waits on, and `/live` answers `200` for as long as the process is up, so a container that could not reach its database reported healthy and was handed traffic
- Bind the app's published port to loopback by default, `8000:8000` published on `0.0.0.0`, so with `Traefik` in front the app was still reachable directly in plaintext from anywhere that could route to the host, skipping the proxy's TLS and its middleware, override `APP_BIND_ADDRESS` to publish deliberately
- Gate `setup.sh` on real container health, the readiness loop read `docker compose ps` by column position and landed on `CREATED`, so every container looked pending, the loop always ran its full thirty iterations, and setup ended with a flat sixty-second sleep that checked nothing and reported nothing
- Record the generated `Traefik` dashboard password in `.env` instead of discarding it, `assemble.py` hashed it into `.htpasswd` and let the plaintext go out of scope, so the dashboard was protected by a password nobody could ever know, and it is now reused rather than rotated on every re-assemble
- Move the vendored containers cache out of `/tmp/containers` and verify it against the pinned commit, the path was fixed under a world-writable directory and reused on existence alone, so any local user could plant compose files a project then ran, and a bumped `REPO_COMMIT` was silently ignored on any machine that had assembled before
- Stop the file dedup migrations aborting an upgrade on data the final schema accepts, the chain enforced a global unique `content_hash` and then a `(tenant_id, content_hash)` constraint on the way to a schema that only requires `(tenant_id, uploaded_by, content_hash)`, so two tenants holding the same file stranded the database partway through with no way forward, only the final constraint is enforced now
- Stop `OpenTelemetry` printing every span to stdout in staging and production, a multi-line JSON span landed in the middle of the one-object-per-line log stream and broke any shipper parsing it
- Configure logging before the lifespan's first log line, `application_starting` went out through `structlog`'s default console renderer, so in production it appeared as coloured text among the JSON with no correlation ID and no service context
- Stop `synchronize.sh` resetting `include_redbeat`, `timezone` and `storage_region` on every run, it rebuilds the answers from the project's own files and none of those three were readable back, so `celery-redbeat` being an unconditional dependency flipped every project to `RedBeat`, and the other two fell through to their defaults
- Use the `storage_region` answer for `STORAGE_REGION`, the question was asked and the answer then discarded for a hardcoded `us-east-1`
- Give `celery beat` a writable directory for its schedule, the default scheduler persists to the working directory and `/app` is root-owned while the container runs as `appuser`, so beat died at startup with `PermissionError` and no periodic task ever ran in a project using the default scheduler
- Percent-encode the database credentials in `DATABASE_URI` and escape the URL for `Alembic`, a password holding `/`, `#` or `?` failed URL parsing so the application would not start at all, a `%` produced a malformed escape, and the encoded URL then killed every migration with `invalid interpolation syntax` because `Alembic` writes it through `configparser`
- Stop `delete_object` reporting a failed delete as a successful one, every `ClientError` was swallowed as "already deleted", so a bucket policy without `s3:DeleteObject` turned each purge into a silent no-op that dropped the row, kept the blob and logged nothing
- Stop publishing an uncommitted feature-flag state to `Redis`, and give the keys a TTL, the service pushed the new state from inside the transaction, so a request that rolled back afterwards left every instance on a value the database never held, and with no expiry on the key it stayed that way until someone flushed `Redis` by hand
- Answer an oversized upload with a `413` instead of a `500`, the size guard raised a plain `FileServiceError` and nothing on the route caught it, so sending a file over the 25MB limit read as a server fault
- Reject an unknown `?role=` on `GET /users` and an unsortable `?sort_by=` on `GET /tenants` with a `422` instead of a `500`, the role went straight into `UserRole(...)` and raised `ValueError` inside the handler, and `sort_by` reached `getattr` unchecked, so `?sort_by=metadata` handed SQLAlchemy's `MetaData` object to `order_by`
- Pass the list filters through user search, `?search=` built `is_active` and `role` and then dropped them on the way to the repository, so an admin narrowing a search still got deactivated users and every role back, with nothing to indicate the filter had been ignored
- Fail closed when a tenant-scoped query runs with no tenant context, and add `system_context()` for deliberate cross-tenant access
- Make `AuditLogRepository.get_recent_failures` fail closed too, it had its own hand-rolled tenant filter that silently returned every tenant's failed audit records when no tenant context was set
- Stop 2FA sign-in returning a 500 and locking the account out, `_consume_challenge` looked the user up without `system_context()` on an unauthenticated endpoint, so the fail-closed tenant filter rejected every verification after the challenge had already been consumed
- Close a 2FA bypass reachable through OAuth, magic link, and WebAuthn sign-in
- Authenticate WebSocket endpoints
- Check the blacklist on refresh tokens
- Place the CORS middleware outermost in the stack
- Tenant-scope `AuditLogRepository.get_recent_failures`, `increment_token_version`, graveyard recovery, and tenant slug lookup
- Encrypt `actor_email` on `audit_logs`
- Recompute `email_hash` when `email` is cleared, and stop `hash_for_search` breaking after key rotation
- Resolve an `email_hash` collision during erasure
- Complete GDPR erasure for phone, TOTP secret, and 2FA credentials
- Deduplicate recovery codes within a batch, and harden TOTP recovery-code verification against races and abuse
- Make `decrement_reference_count`, `update_profile` token-version bumps, and other update paths single atomic statements
- Close races on file upload content hashing and outbox double dispatch
- Propagate `tenant_id` through outbox event publishing
- Stop re-uploading previously deleted content returning a 500 forever, the soft-deleted row still won the unique-constraint conflict but was never revived, so `create_or_increment` succeeded and then could not find its own row
- Stop a duplicate upload that loses the dedup race from deleting the winner's blob, object keys are content-addressed so both racers wrote the same bytes to the same key and the "discard the loser" cleanup purged the only copy
- Stop deleting one file reference from retiring the row every other reference shares, `FileService.delete` soft-deleted unconditionally, so the remaining referencers got "File not found." on a file they still owned
- Respect soft deletes in email-exists checks, feature flag lookups, and tenant slug lookups
- Stop the async circuit breaker from crashing
- Stop audit log write failures from poisoning the session
- Give anonymous idempotency keys distinct scopes
- Fix an unstable sort order in the tenant repository
- Fix a tenant search index gap and a cache stampede
- Drop redundant secondary indexes on primary key columns
- Register missing tables in `models/__init__`
- Make the `unaccent` search path immutable
- Generate a real `RABBITMQ_ERLANG_COOKIE` secret
- Backfill missing keys in `.env`, not just placeholder values, and preserve volumes across setup runs
- Track the full commit SHA in `.copier/.version`, and record it before Copier runs
- Fix `synchronize.sh` version tracking, commit tracking, inline conflict handling, and a redundant clone
- Stop `synchronize.sh` from `source`ing `.env` wholesale, a free-text field containing a space (an ordinary superuser name) crashed the script outright
- Assert a single Alembic head in CI, and fix a CI port conflict causing double migration
- Scope CI/CD to conditional secrets, and harden workflow permissions
- Backfill `MINIO_DEFAULT_BUCKET`, `MAILPIT_UI_AUTH`, and `POSTGRESQL_HOST` in `.env`, closing a gap where `docker compose config` failed once MinIO, Mailpit, or GlitchTip was enabled
- Let `Alembic` itself find the heads in the CI check, it matched the revision lines with a regex that only accepted double quotes, so every migration `alembic revision` generated was invisible to it, a fork between two of them passed and relinking onto one reported a head that `alembic heads` disagreed with

### Security

- Add `.github/dependabot.yml` to a project that is not `nested`, a weekly pull request for each new `Pillow` release, since it decodes every uploaded image and a project's `uv.lock` is not synced from the template
- Read an uploaded image with the one `Pillow` decoder its declared type allows, refuse image types other than JPEG, PNG, WebP and GIF instead of storing them with their location, refuse an image whose metadata cannot be read, and report an unreadable image in the thumbnail task instead of retrying it
- Stop sending stack frame locals to Sentry, a failed request's locals held its raw headers, cookies and query string, which no key filter matched, and scrub the JSON log lines in breadcrumbs and logged errors by the same keys as the rest of an event
- Update `dnspython` to 2.9.2 in `uv.lock`, clearing a high excessive memory and CPU use finding (GHSA-vvf4-9x63-8xvv)
- Neutralize an unverified account when a Google or Apple sign in links to it instead of linking it, and bind email verification tokens to the address
- Remove a user's passkeys on password reset
- Pin that an email change through `update_profile` needs `current_password` when the account has one
- Ask for the authenticator code in `totp_code` as well as `current_password` before an email change through `PATCH /users/me` when 2FA is on, checking the password first so a wrong one spends no code, and answer a missing or wrong proof there with 401 `REAUTH_REQUIRED` instead of 400, counting wrong passwords against the password proof attempt limit
- Let an account with no password, made by a Google or Apple sign in, change its email through `PATCH /users/me` after a sign in less than ten minutes old
- Ask for the authenticator code in `totp_code` as well as the current password before a password change through `POST /auth/change-password` or `PATCH /users/me` when 2FA is on, checking the password first so a wrong one spends no code, and answer a missing or wrong proof there with 401 `REAUTH_REQUIRED` instead of 400, counting wrong passwords against the password proof attempt limit
- Run the vendored `PostgreSQL` as its own user, uid 70, the server no longer starts as root and the entrypoint skips the outdated `gosu`
- Move the vendored `Redis` and the CI service to `8.10-alpine`, `7.4` carried high `OpenSSL` findings fixed only on the 8 line
- Patch the vendored `Traefik` to `v3.7.15`, `nginx` to `1.30-alpine` and `SeaweedFS` to `4.48`, clearing their fixed high and critical vulnerabilities
- Accept passkeys from the native apps, `WebAuthn` only accepted `FRONTEND_HOST` as the origin, so a passkey made in the `Android` app, which presents its signing certificate's hash instead, always failed verification
- Check every `X-Forwarded-For` address against `ADMIN_ALLOWED_NETWORKS` too, a `FORWARDED_ALLOW_IPS` that missed the proxy made every visitor look like the proxy's private address and opened `/admin` to the internet
- Refuse `/admin` to a superuser without 2FA outside `local`, a password alone opened the most privileged session there is
- Give `/admin` sessions their own token type, checked against `token_version` and revoked on sign-out, the cookie carried an ordinary access token that the API accepted as a bearer for two hours, that outlived a password change, and that a copy kept working after signing out
- Escape recipient values in the HTML body of `send_batch_emails`, a name carrying markup became part of the message
- Ask the administration sign-in for the second factor and rate limit it, a superuser who turned 2FA on still signed in to `/admin` with the password alone, and the form had no throttle against guessing
- Export every API key in the GDPR data export, the underlying `list()` defaults to twenty and nothing overrode it, so a user with more keys silently got the first twenty, and report when the audit activity is truncated instead of capping it silently
- Run the `Celery` worker probes off the event loop and stop reporting a broker outage as a healthy idle cluster, three inline `inspect` calls froze the whole process for up to three seconds per request, and any failure was swallowed into a `200` with zeros
- Stop `CacheService.get_or_set` treating a cached `None` as a miss, a `compute()` returning `None` was recomputed on every call and never served, and lock-losing callers polled for a value that could never appear, so the stampede protection guaranteed a stampede
- Stop holding a `FOR UPDATE` lock across recovery-code hashing, every attempt pinned all of a user's unused codes for up to ten sequential `bcrypt` comparisons, so anyone with a challenge token could stall the account's recovery path, single use is now enforced by a conditional update
- Set `FORWARDED_ALLOW_IPS` for the app container, `uvicorn` defaults it to `127.0.0.1` and the reverse proxy is a separate container, so `X-Forwarded-For` was ignored and every request looked like it came from the proxy, collapsing the per-IP auth rate limiter into one bucket for the whole internet
- Stop the idempotency middleware caching `4xx` responses, a `429` or an expired-token `401` stuck to the key for `IDEMPOTENCY_TTL_HOURS` (24 by default) and was replayed long after the client had waited or re-authenticated
- Stop the WebSocket broadcast relay dying permanently when a client connects or disconnects mid-broadcast, the fan-out iterated the live connection set across `await`s, so `RuntimeError: Set changed size during iteration` escaped the relay task and no broadcast was delivered again until the process restarted
- Fix the docs `Content-Security-Policy` blocking `Swagger` and `ReDoc`, `Swagger` rendered a completely blank page because its inline bootstrap script was refused, and `ReDoc` rendered "Something went wrong"
- Stop `backup.sh` sourcing `.env` as shell, an ordinary superuser name containing a space killed the nightly backup silently under `set -e`, and a `$(...)` in any value executed on every run
- Gitignore `backups/` and `*.sql.gz`, database dumps were landing in the working tree where `git add -A` would sweep them up
- Refuse to start a staging or production deployment whose CORS origins point at the local machine, `FRONTEND_HOST` defaults to `http://localhost:5173` and is served with `allow_credentials=True`, so an unset value returned authenticated responses to whatever the victim ran on that port, and mailed reset links pointing at their own machine
- Stop `/auth/webauthn/login/begin` disclosing whether an address has an account, `challenge_session_key` was omitted only for real accounts and `allowCredentials` was populated only for real accounts, which also handed out their credential IDs, and rate limit both WebAuthn login endpoints per client IP
- Close a user-enumeration oracle on `/auth/forgot-password` and `/auth/magic-link`, the per-user token cooldown only fires for addresses that exist, so a 429 on a repeated request confirmed the account was real despite both endpoints documenting an unconditional 204
- Rate limit `/auth/google` and `/auth/google/callback` per client IP, the Google state token's own cooldown was keyed on the shared `redirect_uri`, so one anonymous request 429'd every other Google sign-in in the deployment for ten seconds, repeatable indefinitely
- Stop `FeatureFlagService.delete_flag` reporting success for a delete that matched nothing, feature flags read globally but wrote per tenant, so a superuser could evict any flag from Redis, disabling it deployment-wide, while the row survived and the API answered 204
- Scope file deduplication to the uploader, not the tenant, uploading content a colleague had already uploaded returned their row, exposing their filename and visibility and stranding a reference the caller could never release
- Enforce tenant deactivation and deletion at every auth path, offboarding an organization revoked nothing, so its members' access tokens kept working until they expired and its API keys kept working forever
- Verify API keys through `APIKeyService`, the repository path it replaced ran `bcrypt` synchronously on the event loop, returned early for an unknown key ID so response time revealed which IDs exist, and never stamped `last_used_at`
- Namespace blob object keys by tenant, deduplication is per tenant but the keys were global, so one tenant's file purge deleted the bytes another tenant's rows still pointed at
- Serve Swagger, ReDoc, and `openapi.json` only in local development, a deployed project published its entire API surface to anonymous callers
- Stop `.env.example` shipping real secrets, the scrub in `setup.sh` missed `METABASE_DATABASE_PASSWORD`, `DATABASE_URL`, and `REDIS_URL`, and was skipped entirely on the sync path where `copier update` re-renders every secret into a file that is not gitignored
- Keep secrets out of scaffolding output
- Auto-generate every secret Copier collects when left empty
- Add supply-chain pinning for third-party GitHub Actions and container images
- Tell the current address when an email change waits for its link, from `PATCH /users/me` or an administrator, with the new address masked, so the owner hears of a change they did not ask for

## [0.2.0] - 2026-05-14

### Added

- Add Feature Flags admin API endpoints (CRUD + toggle)
- Add Feature Flag model, schemas, repository, and service
- Add Feature Flags test suite with cache tier coverage
- Add optional GlitchTip (self-hosted Sentry alternative) to docker-compose
- Add Celery beat schedule for periodic tasks (audit cleanup, cache warm)
- Add WebSocket support (live metrics streaming, health, notifications)
- Add security headers middleware (HSTS, X-Frame-Options, X-Content-Type)
- Add AI bot/crawler blocking (GPTBot, ClaudeBot, etc.)
- Add Celery worker monitoring endpoint (/api/v1/workers)
- Add GitHub Actions CI/CD workflow (lint, test, security scan)
- Add scripts/setup.sh for automated project setup
- Add Traefik reverse proxy config with Let's Encrypt SSL

### Changed

- Rename apikeys.py to api_keys.py for Python naming conventions
- Add async lock to Redis singleton for thread-safe initialization
- Add threading lock to CircuitBreakerService for concurrent safety
- Hoist sentry_sdk.capture_exception into global error handler
- Update README: automated setup, API docs, WebSocket, security, worker monitoring
- Clean up duplicate sections in README (635 to ~600 lines)

### Fixed

- `/auth/me` endpoint returns UserResponse (no longer exposes `hashed_password`)
- get_any_auth dependency injection with get_optional_current_user
- All UUID wrapping redundancies removed from tenant_id/user_id usage
- custom_generate_unique_id handles routes without tags gracefully
- Sentry/GlitchTip now receives exceptions from global handler

## [0.1.0] - 2026-03-30

### Added

- Add GZip compression middleware
- Add configurable database pool settings
- Add Redis max connections config
- Add metrics endpoint for monitoring
- Add pre-commit hooks configuration
- Add OpenTelemetry tracing support
- Add Request ID middleware for request tracing
- Add Celery support with RabbitMQ broker
- Add Feature Flags system with 3-tier cache (memory/Redis/DB)

### Changed

- Optimize Dockerfile with multi-stage build
- Normalize UUID types across all models for consistency
- Hoist time import to module level in request logging
- Make Redis singleton initialization async-safe with lock
- Fix `get_any_auth` dependency injection pattern
- Convert CELERY_BROKER_URL to computed field (removes side-effect)

### Fixed

- `/auth/me` endpoint no longer exposes `hashed_password`
- RequestIDMiddleware properly registered in middleware chain
- Tracing hook added to application lifespan
- Empty task stubs implemented with actual logic (API key expiry cleanup)
- Circuit breaker dict access made thread-safe
- Type annotations and docstrings standardized across all modules

## [0.0.2] - 2024-02-27

### Added

- Added PostgreSQL psycopg adapter
- Added SQLModel database ORM

### Changed

- Migrate from Cookiecutter to Copier for rendering project templates

## [0.0.1] - 2024-02-08

### Added

- Initial release of the project including:
  - Git files
  - IDE configurations
  - project structure
  - dependency management
  - database migrations
  - data validation
  - web server
