"""Tests for how the Celery worker and beat log."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest
import structlog
from celery.signals import setup_logging

# Connects the worker's signal receivers.
import app.celery_app  # noqa: F401
from app.core.logging import get_logger


@pytest.fixture
def fresh_structlog() -> Iterator[None]:
    """Start from `structlog`'s defaults, as a new worker process does."""
    saved = structlog.get_config()
    structlog.reset_defaults()
    yield
    structlog.configure(**saved)


@pytest.mark.usefixtures("fresh_structlog")
def test_worker_log_lines_go_through_standard_logging(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A line a task logs reaches standard logging, where Sentry listens."""
    # The same signal and arguments Celery sends as the worker or beat starts.
    setup_logging.send(
        sender=None, loglevel=logging.INFO, logfile=None, format="", colorize=False
    )

    with caplog.at_level(logging.INFO):
        get_logger("app.tasks.export").error("export_failed", job_id="job-1")

    assert [
        record.name
        for record in caplog.records
        if "export_failed" in record.getMessage()
    ] == ["app.tasks.export"]
