"""Tests for what Sentry gets from the Celery worker and beat."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from collections.abc import Iterator

import pytest
import sentry_sdk
import structlog
from celery import Celery
from celery.signals import beat_init
from celery.signals import celeryd_init
from celery.signals import setup_logging
from celery.utils.dispatch import Signal
from sentry_sdk.envelope import Envelope
from sentry_sdk.integrations import logging as sentry_logging
from sentry_sdk.integrations.celery import CeleryIntegration

import app.celery_app
from app.core.logging import get_logger
from app.core.settings import settings

DSN = "https://public@sentry.example.com/1"
CUSTOMER_EMAIL = "task-person@example.com"
CUSTOMER_ADDRESS = "203.0.113.41"

# A separate app, so the test task stays out of the real app's registry. The
# worker's signal receivers listen to every app.
tasks = Celery("sentry-tests", set_as_current=False)


# Parameter names the key scrub does not match, so only the data collection
# settings keep the values out of the task's arguments and stack frames.
@tasks.task(name="tests.export_customer")
def export_customer(recipient: str, origin: str) -> None:
    """Fails the way a task does when the service it calls refuses it."""
    raise RuntimeError("export service refused the request")


@pytest.fixture(autouse=True)
def ignored_loggers() -> Iterator[None]:
    """Keep the `celery` logger a started worker ignores from outliving the test.

    The loggers Sentry's Celery integration ignores stay ignored, since Sentry
    ignores them once per process, as a worker's integration is set up, and a
    later test would otherwise get Celery's own line about a failed task as a
    second event.
    """
    ignored = "celery" in sentry_logging._IGNORED_LOGGERS_EVENTS
    yield
    if not ignored:
        sentry_logging._IGNORED_LOGGERS_EVENTS.discard("celery")


@pytest.fixture
def worker_envelopes(
    start_sentry: Callable[..., list[Envelope]], monkeypatch: pytest.MonkeyPatch
) -> Iterator[list[Envelope]]:
    """Start logging and Sentry as a worker does, recording what Sentry sends."""
    saved = structlog.get_config()
    structlog.reset_defaults()
    # The module's logger keeps the configuration it first logged with.
    monkeypatch.setattr(app.celery_app, "logger", get_logger("celery"))
    # Locally the worker leaves Sentry off, so the recording client stays.
    monkeypatch.setattr(settings, "ENVIRONMENT", "local")
    envelopes = start_sentry(CeleryIntegration())
    setup_logging.send(
        sender=None, loglevel=logging.INFO, logfile=None, format="", colorize=False
    )
    celeryd_init.send(sender="worker@test", instance=None, conf=None, options={})
    yield envelopes
    structlog.configure(**saved)


def test_failed_task_reports_its_exception_once_without_its_arguments(
    worker_envelopes: list[Envelope],
) -> None:
    """A failed task reports its exception once, with its stack trace and
    without the customer data it was sent."""
    export_customer.apply(args=(CUSTOMER_EMAIL, CUSTOMER_ADDRESS))
    sentry_sdk.flush()

    items = [
        (item.type, json.loads(item.get_bytes()))
        for envelope in worker_envelopes
        for item in envelope.items
    ]
    events = [payload for kind, payload in items if kind == "event"]
    scanned = json.dumps(items)

    assert (
        len(events),
        [
            (
                exception["value"],
                exception["stacktrace"]["frames"][-1]["function"],
            )
            for event in events
            for exception in event.get("exception", {}).get("values", [])[-1:]
        ],
        CUSTOMER_EMAIL in scanned,
        CUSTOMER_ADDRESS in scanned,
    ) == (
        1,
        [("export service refused the request", "export_customer")],
        False,
        False,
    )


@pytest.fixture
def no_sentry() -> Iterator[None]:
    """Leave no Sentry client behind for the next test."""
    yield
    sentry_sdk.get_client().close()
    sentry_sdk.get_global_scope().set_client(None)


@pytest.mark.usefixtures("no_sentry")
@pytest.mark.parametrize("signal", [celeryd_init, beat_init], ids=["worker", "beat"])
@pytest.mark.parametrize(
    ("environment", "starts"), [("production", True), ("local", False)]
)
def test_worker_and_beat_start_sentry_outside_local_runs(
    signal: Signal,
    environment: str,
    starts: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The worker and beat start Sentry as they start, except in local runs."""
    monkeypatch.setattr(settings, "ENVIRONMENT", environment)
    monkeypatch.setattr(settings, "SENTRY_DSN", DSN)

    signal.send(sender=None)

    client = sentry_sdk.get_client()
    assert (client.is_active(), client.dsn) == (starts, DSN if starts else None)
