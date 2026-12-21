"""Sentry options and the scrubbers that keep client data out of Sentry.

This lives outside `app.main` so a process can start Sentry without building
the API, which imports every router, every task module and `app.celery_app`.
"""

from __future__ import annotations

import json
import logging
from typing import Any

import sentry_sdk
from sentry_sdk.integrations.logging import LoggingIntegration
from sentry_sdk.types import Breadcrumb
from sentry_sdk.types import BreadcrumbHint
from sentry_sdk.types import DataCollectionUserOptions
from sentry_sdk.types import Event
from sentry_sdk.types import Hint
from sentry_sdk.types import SamplingContext

from app.core.settings import settings

# Keys whose values are redacted from Sentry events, in addition to
# `SENTRY_DATA_COLLECTION`, as defense in depth against PII/secret leakage via
# request data, extra context and log lines.
SENTRY_SENSITIVE_KEYS = (
    "password",
    "token",
    "secret",
    "authorization",
    "email",
    "phone",
    "totp",
    "recovery_code",
    # Client IP keys. `sentry-sdk` 2 scrubbed `ip_address`, `remote_addr` and
    # the forwarded IP headers by default, 3 scrubs none of them.
    "ip_address",
    "remote_addr",
    "client_ip",
    "forwarded_for",
    "real_ip",
)

# `sentry-sdk` 3 dropped `send_default_pii` and by default collects user IPs,
# cookies, request and response bodies, query strings, database and Redis
# values, task arguments and AI prompts. This keeps them out of the request
# data and traces, as `send_default_pii=False` did in `sentry-sdk` 2, and also
# drops the request bodies and query strings that 2 still sent. Request headers
# also land on trace spans, which `before_send` never sees, so the client IP
# headers a proxy adds are redacted here. Stack frame locals are off, since a
# failed route's `scope` and `request` locals hold the raw headers, cookies and
# query string, which no key filter matches.
SENTRY_DATA_COLLECTION: DataCollectionUserOptions = {
    "user_info": False,
    "cookies": {"mode": "off"},
    "http_headers": {
        "request": {
            "mode": "denylist",
            "terms": ["forwarded", "real-ip", "client-ip", "connecting-ip"],
        }
    },
    "http_bodies": [],
    "url_query_params": {"mode": "off"},
    "graphql": {"variables": False},
    "gen_ai": {"inputs": False, "outputs": False},
    "mcp": {"inputs": False, "outputs": False},
    "database_query_data": False,
    "queues": False,
    "stack_frame_variables": False,
}

# The outbox poll runs every 10 seconds and Docker's health check calls
# `/ready` every 30, about 8,600 and 2,900 traces a day that show nothing new.
# A failure in them still reaches Sentry as an event, which tracing does not
# decide.
UNTRACED_TASKS = frozenset({"app.tasks.outbox.process_outbox"})
UNTRACED_PATHS = frozenset(
    f"{settings.API_V1_STR}/{probe}" for probe in ("live", "ready", "health")
)
# The tasks the outbox poll sends carry the poll's trace, which is never sampled.
EVENT_TASK_PREFIX = "app.events."


def _scrub_sensitive_data(data: Any) -> Any:  # noqa: ANN401
    """Recursively redact known-sensitive keys from Sentry event data.

    Args:
        data: A Sentry event, or any nested value within one.

    Returns:
        The same structure with values under sensitive keys replaced.
    """
    if isinstance(data, dict):
        return {
            key: "[Filtered]"
            if isinstance(key, str)
            and any(sensitive in key.lower() for sensitive in SENTRY_SENSITIVE_KEYS)
            else _scrub_sensitive_data(value)
            for key, value in data.items()
        }
    if isinstance(data, list):
        return [_scrub_sensitive_data(item) for item in data]
    return data


def _log_line_fields(line: Any) -> dict[str, Any] | None:  # noqa: ANN401
    """Read the fields of a log line `structlog` rendered to JSON.

    In staging and production `structlog` renders each line to one JSON
    string, which Sentry sees as a plain string.

    Args:
        line: A log line, or any other value.

    Returns:
        The line's fields, or None when it is not a JSON object.
    """
    if not isinstance(line, str):
        return None
    try:
        fields = json.loads(line)
    except ValueError:
        return None
    return fields if isinstance(fields, dict) else None


def _scrub_log_line(line: Any) -> Any:  # noqa: ANN401
    """Redact known-sensitive keys from a log line.

    Args:
        line: A log line, or any other value, which is returned unchanged.

    Returns:
        The line with values under sensitive keys replaced.
    """
    fields = _log_line_fields(line)
    if fields is None:
        return line
    return json.dumps(_scrub_sensitive_data(fields))


def _before_send(event: Event, hint: Hint) -> Event | None:
    """Scrub known-sensitive keys from a Sentry event before it is sent.

    Also groups a logged error by its logger and event name.
    """
    scrubbed: Event = _scrub_sensitive_data(event)
    log_entry = scrubbed.get("logentry")
    if log_entry:
        scrubbed["logentry"] = {
            field: _scrub_log_line(value) for field, value in log_entry.items()
        }
        # With no stack trace, Sentry groups a logged error by its message, here
        # the whole JSON line `structlog` renders, whose timestamp, correlation
        # ID and other fields change from line to line, so repeats of one error
        # could split into many issues.
        fields = _log_line_fields(log_entry.get("message"))
        if fields and isinstance(fields.get("message"), str):
            scrubbed["fingerprint"] = [scrubbed.get("logger", ""), fields["message"]]
    return scrubbed


def _before_breadcrumb(crumb: Breadcrumb, hint: BreadcrumbHint) -> Breadcrumb | None:
    """Scrub known-sensitive keys from a log line a breadcrumb carries."""
    if crumb.get("type") == "log" and "message" in crumb:
        crumb["message"] = _scrub_log_line(crumb["message"])
    return crumb


def _traces_sampler(sampling_context: SamplingContext) -> float:
    """Decide whether a request or a task is traced.

    With a sampler set, Sentry no longer follows the caller's decision on its
    own, so this keeps the rule `traces_sample_rate` 1.0 had: trace it, unless
    the caller dropped its trace.

    Args:
        sampling_context: The request's ASGI scope or the task's Celery job,
            and whether the caller sampled the trace.

    Returns:
        The sample rate, 0.0 to drop the trace.
    """
    task = sampling_context.get("celery_job", {}).get("task")
    path = sampling_context.get("asgi_scope", {}).get("path")
    if task in UNTRACED_TASKS or path in UNTRACED_PATHS:
        return 0.0
    if isinstance(task, str) and task.startswith(EVENT_TASK_PREFIX):
        return 1.0
    parent_sampled = sampling_context.get("parent_sampled")
    return 1.0 if parent_sampled is None else float(parent_sampled)


def _sentry_options(dsn: str) -> dict[str, Any]:
    """Build the `sentry_sdk.init` options for a DSN.

    Args:
        dsn: The Sentry or GlitchTip DSN events are sent to.

    Returns:
        The keyword arguments for `sentry_sdk.init`.
    """
    return {
        "dsn": dsn,
        "release": settings.RELEASE,
        "traces_sampler": _traces_sampler,
        "data_collection": SENTRY_DATA_COLLECTION,
        "before_send": _before_send,
        "before_breadcrumb": _before_breadcrumb,
        # `sentry-sdk` 3 sends every log line at INFO and above as a Sentry
        # log and no longer turns an ERROR line into an event, the reverse of
        # 2. App logs already go to stdout, and a line like
        # `auth_rate_limit_exceeded` carries the client IP, while an error that
        # is logged and handled, like `google_token_refused`, should still
        # open an issue.
        "integrations": [LoggingIntegration(level=None, event_level=logging.ERROR)],
    }


def init_sentry() -> None:
    """Start Sentry in this process when a DSN is set, outside local runs."""
    if settings.SENTRY_DSN and settings.ENVIRONMENT != "local":
        sentry_sdk.init(**_sentry_options(str(settings.SENTRY_DSN)))
