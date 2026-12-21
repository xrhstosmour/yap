"""Tests for how Sentry groups the errors the app logs."""

from __future__ import annotations

import json
from collections.abc import Callable
from collections.abc import Iterator

import pytest
import sentry_sdk
import structlog
from sentry_sdk.envelope import Envelope

from app.core.logging import get_logger
from app.core.logging import setup_logging
from app.core.settings import settings


@pytest.fixture
def production_logging(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Log as staging and production do, one JSON line per log call."""
    saved = structlog.get_config()
    monkeypatch.setattr(settings, "ENVIRONMENT", "production")
    setup_logging("INFO")
    yield
    structlog.configure(**saved)


@pytest.mark.usefixtures("production_logging")
def test_logged_errors_group_by_logger_and_event_name(
    start_sentry: Callable[..., list[Envelope]],
) -> None:
    """Repeats of one logged error share an issue, whatever their fields."""
    envelopes = start_sentry()

    get_logger("app.orders").error("order_export_failed", job_id="job-1")
    get_logger("app.orders").error("order_export_failed", job_id="job-2")
    get_logger("app.orders").error("order_refund_failed", job_id="job-3")
    get_logger("app.billing").error("order_export_failed", job_id="job-4")
    sentry_sdk.flush()

    fingerprints = [
        json.loads(item.get_bytes()).get("fingerprint")
        for envelope in envelopes
        for item in envelope.items
        if item.type == "event"
    ]
    assert fingerprints == [
        ["app.orders", "order_export_failed"],
        ["app.orders", "order_export_failed"],
        ["app.orders", "order_refund_failed"],
        ["app.billing", "order_export_failed"],
    ]
