"""Tests for what Sentry gets from the Celery worker and beat."""

from __future__ import annotations

import json
import logging
import sys
from collections.abc import Callable
from collections.abc import Iterator
from typing import NoReturn
from unittest.mock import MagicMock

import pytest
import sentry_sdk
import structlog
from celery import Celery
from celery import Task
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

# tests/core/test_celery_app.py can leave bare MagicMock stubs for the task
# modules in sys.modules, see tests/tasks/test_cleanup.py.
for _module in ("cache", "cleanup", "email", "outbox"):
    if isinstance(sys.modules.get(f"app.tasks.{_module}"), MagicMock):
        del sys.modules[f"app.tasks.{_module}"]

from app.tasks import cache  # noqa: E402
from app.tasks import cleanup  # noqa: E402
from app.tasks import email  # noqa: E402
from app.tasks import outbox  # noqa: E402

DSN = "https://public@sentry.example.com/1"
CUSTOMER_EMAIL = "task-person@example.com"
CUSTOMER_ADDRESS = "203.0.113.41"
# A caller's trace header with its sampled flag off.
DROPPED_TRACE = "771a43a4192642f0b136d5159a501700-1234567890abcdef-0"

# A separate app, so the test task stays out of the real app's registry. The
# worker's signal receivers listen to every app.
tasks = Celery("sentry-tests", set_as_current=False)


# Parameter names the key scrub does not match, so only the data collection
# settings keep the values out of the task's arguments and stack frames.
@tasks.task(name="tests.export_customer")
def export_customer(recipient: str, origin: str) -> None:
    """Fails the way a task does when the service it calls refuses it."""
    raise RuntimeError("export service refused the request")


@tasks.task(name=app.celery_app.celery_app.conf.beat_schedule["process-outbox"]["task"])
def poll_outbox() -> None:
    """Fails the way the outbox poll beat sends does when its database is down."""
    raise ConnectionError("the database refused the connection")


@tasks.task(name="app.events.order_shipped")
def order_shipped() -> None:
    """Handles an event the outbox poll sends."""


@tasks.task(name="tests.export_report")
def export_report() -> None:
    """Exports a report."""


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


def _refuse_connection(*args: object, **kwargs: object) -> NoReturn:
    """Fails the way a database, cache or mail server that is down does."""
    raise ConnectionError("the service refused the connection")


DATABASE = "app.database.celery_session_factory"
CACHE = "app.tasks.cache.get_cache"
MAIL_SERVER = "smtplib.SMTP"

# Each task, its arguments and the call that fails.
FAILING_TASKS: list[tuple[Task, tuple[object, ...], str]] = [
    (cache.warm_cache, (), CACHE),
    (cache.clear_cache, (), CACHE),
    (cleanup.cleanup_old_audit_logs, (), DATABASE),
    (cleanup.cleanup_expired_api_keys, (), DATABASE),
    (cleanup.purge_graveyard, (), DATABASE),
    (cleanup.generate_reports, (), DATABASE),
    (cleanup.purge_outbox, (), DATABASE),
    (outbox.process_outbox, (), DATABASE),
    (
        email.send_email_task,
        (CUSTOMER_EMAIL, "Hello", "Body"),
        MAIL_SERVER,
    ),
    # A batch logs each recipient it could not send to and carries on, so only
    # the batch call itself failing fails the task.
    (
        email.send_batch_emails_task,
        ([{"email": CUSTOMER_EMAIL}], "Hello", "Body"),
        "app.core.email.send_batch_emails",
    ),
    (
        email.send_template_email_task,
        (CUSTOMER_EMAIL, "Hello", "welcome.html"),
        MAIL_SERVER,
    ),
]


@pytest.mark.parametrize(
    ("task", "arguments", "dependency"),
    FAILING_TASKS,
    ids=[task.__name__ for task, _, _ in FAILING_TASKS],
)
def test_failed_app_task_reports_only_its_exception(
    worker_envelopes: list[Envelope],
    monkeypatch: pytest.MonkeyPatch,
    task: Task,
    arguments: tuple[object, ...],
    dependency: str,
) -> None:
    """A task whose database, cache or mail server is down reports its
    exception once, with no second event for a log line about it, even when
    the task retries first."""
    monkeypatch.setattr(dependency, _refuse_connection)

    task.apply(args=arguments)
    sentry_sdk.flush()

    events = [
        json.loads(item.get_bytes())
        for envelope in worker_envelopes
        for item in envelope.items
        if item.type == "event"
    ]
    assert [
        [
            exception["type"]
            for exception in event.get("exception", {}).get("values", [])
        ]
        for event in events
    ] == [["ConnectionError"]]


def _traces(envelopes: list[Envelope]) -> int:
    """Count the traces Sentry sent, each a root span."""
    return sum(
        span["is_segment"]
        for envelope in envelopes
        for item in envelope.items
        if item.type == "span"
        for span in json.loads(item.get_bytes())["items"]
    )


def test_outbox_poll_is_not_traced_but_its_failure_is_reported(
    worker_envelopes: list[Envelope],
) -> None:
    """The outbox poll, which runs every 10 seconds, sends no trace, and a failed
    poll still reports its exception."""
    poll_outbox.apply()
    sentry_sdk.flush()

    exceptions = [
        exception["type"]
        for envelope in worker_envelopes
        for item in envelope.items
        if item.type == "event"
        for exception in json.loads(item.get_bytes())
        .get("exception", {})
        .get("values", [])
    ]
    assert (_traces(worker_envelopes), "ConnectionError" in exceptions) == (
        0,
        True,
    )


@pytest.mark.parametrize(
    ("task", "headers", "traced"),
    [
        (export_report, {}, 1),
        (export_report, {"sentry-trace": DROPPED_TRACE}, 0),
        (order_shipped, {"sentry-trace": DROPPED_TRACE}, 1),
    ],
    ids=["task", "task-the-caller-dropped", "event-the-outbox-poll-sent"],
)
def test_task_is_traced_unless_its_caller_dropped_the_trace(
    worker_envelopes: list[Envelope],
    task: Task,
    headers: dict[str, str],
    traced: int,
) -> None:
    """A task is traced unless its caller dropped the trace, except an event the
    outbox poll sends, since the poll drops every trace of its own."""
    task.apply(headers=headers)
    sentry_sdk.flush()

    assert _traces(worker_envelopes) == traced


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
