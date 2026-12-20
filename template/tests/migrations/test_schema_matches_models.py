"""The migrations build the schema the models declare.

A generated project's CI runs `alembic check`, which fails on any difference,
while the template's own CI did not, so `webauthn_credentials` shipped without
four indexes its model declares and failed that step in every new project.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from sqlalchemy.engine import make_url

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_migrations_build_the_schema_the_models_declare(test_database: str) -> None:
    """Runs in a new interpreter, where only `app.models` fills the metadata.

    In this one a test that declares its own table, such as the base
    repository's, would show up as a table the migrations never create.
    """
    result = subprocess.run(
        [sys.executable, "-m", "alembic", "check"],
        cwd=PROJECT_ROOT,
        env={**os.environ, "POSTGRESQL_DATABASE": make_url(test_database).database},
        capture_output=True,
        text=True,
        check=False,
    )

    assert result.returncode == 0, result.stdout + result.stderr
