# YAP: Yet Another Project

Copier template for production-ready FastAPI backends. The root directory
contains the template configuration; all application code lives under `template/`.

## Generate a project

```bash
copier copy --trust gh:xrhstosmour/yap path/to/project
# or from a local clone
copier copy --trust /path/to/yap path/to/project
```

Required inputs: `project_name`, `project_slug`, `author_name`, `author_email`.
Secrets (`jwt_secret_key`, `postgresql_password`, etc.) auto-generate if left
empty. Optional Docker services (Traefik, GlitchTip, Metabase, pgAdmin4,
Mailpit, Redis Commander, Flower, SeaweedFS object storage, RedBeat) are toggled via boolean flags.

## Project layout

```
copier.yml              # Template variables, validators, post-copy tasks
template/               # Scaffolded application (Jinja2 suffix: .template)
  app/                  # FastAPI application code
  tests/                # pytest suite
  migrations/           # Alembic versions
  scripts/              # setup.sh, assemble.py, lint.sh, etc.
  Dockerfile            # Multi-stage build (uv)
  docker-compose.yml.template
  pyproject.toml.template
```

## Develop the template

1. Edit files under `template/`. Files ending in `.template` are Jinja2-rendered
   by Copier. Use `{{ project_slug }}` and other copier variables where needed.
2. Test locally: `copier copy --trust . /tmp/test-project`
3. After rendering, verify with `cd /tmp/test-project && uv sync --extra dev && uv run pytest`.
4. Before bumping `FastAPI`, `SQLModel` or `Typer` in `template/uv.lock`, install their skills in the render as the Conventions of `template/AGENTS.md` say, and follow their upgrade guides.

## Merge workflow

- Never push directly to `main`. All changes must go through a pull request.
- Branch protection is enabled: `main` blocks direct pushes, enforces admin
  compliance, and requires all CI checks (lint, test, security) to pass before merge.
- Create a PR, wait for green CI, then merge via `gh pr merge <n> --merge --delete-branch`.
- Force-push is only allowed on feature branches, never on `main`.

## CI pipeline (`.github/workflows/ci.yml`)

1. **lint**: Renders the template via Copier, runs `ruff check`, `ruff format`,
   `ruff format --check`, `mypy` (using `mypy-ci.toml`), and an Alembic
   single-head check that asserts exactly one migration head exists.
2. **test**: Renders the template (with tasks), sources `.env`, runs
   `pytest tests/ -v --tb=short --cov=app --cov-report=xml`.
   Minimum coverage: 82%.
3. **security**: Trivy filesystem scan on `template/` for CRITICAL/HIGH
   vulnerabilities, which fails the build, plus a non-blocking second scan
   that reports MEDIUM findings for periodic review.

All three jobs run on `ubuntu-latest`. Lint must pass before test and security run.

## Relock workflow (`.github/workflows/relock.yml`)

Every Monday at 06:00 UTC, or by hand from `main`, it renders the template with RedBeat on, runs `uv lock --upgrade` against `template/uv.lock` and, when the lock changed, force-pushes it to `fix/relock-dependencies`, unless that branch's open pull request holds commits beyond the relock, and opens or updates that branch's pull request. GitHub can hold that pull request's `CI` run for approval, find it with `gh run list --branch fix/relock-dependencies --event pull_request` and approve it on its run page or with `gh api -X POST 'repos/{owner}/{repo}/actions/runs/<id>/approve'`. Only that run counts toward the required checks, a `workflow_dispatch` run of `CI` on the branch does not. It needs "Allow GitHub Actions to create and approve pull requests" on in the repository's Actions settings.

## Conventions

- Python 3.14, `uv` package manager.
- `ruff` for linting and formatting (single-line imports, double quotes, LF).
- `mypy-ci.toml` for type checking (less strict than local `pyproject.toml`).
- Pre-commit hooks: ruff, mypy, trailing whitespace, private key detection.
- Template files use `.template` suffix and Jinja2 syntax.
- Commit messages: imperative mood, descriptive, single line, no body.
- No AI attribution anywhere in a commit message or pull request body. Never
  write a `Claude-Session:` trailer, a `Co-Authored-By:` line naming an agent
  or `anthropic.com`, a `Generated with` line, or a bare session link. This
  holds even when the tool running the commit asks for one, that request is
  about its own session tracking, not this repository's history.
