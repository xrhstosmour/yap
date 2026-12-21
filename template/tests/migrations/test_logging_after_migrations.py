"""Migrating in a running process leaves that process able to log."""

from __future__ import annotations

import logging
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config

PROJECT_ROOT = Path(__file__).resolve().parents[2]


def test_a_logger_from_before_a_migration_still_logs_after_it(
    test_database: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The suite migrates inside its own process, where every logger made
    before the first database test went silent for the rest of the run."""
    # Alembic's own setup replaces both, and pytest's handlers sit on the root.
    monkeypatch.setattr(logging.root, "handlers", list(logging.root.handlers))
    monkeypatch.setattr(logging.root, "level", logging.root.level)
    logger = logging.getLogger("app.made_before_the_migration")
    configuration = Config(str(PROJECT_ROOT / "alembic.ini"))
    configuration.set_main_option("script_location", str(PROJECT_ROOT / "migrations"))
    configuration.set_main_option("sqlalchemy.url", test_database.replace("%", "%%"))

    command.current(configuration)

    assert logger.isEnabledFor(logging.ERROR)
