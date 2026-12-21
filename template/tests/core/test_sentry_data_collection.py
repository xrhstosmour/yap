"""Tests for what the app's Sentry options send when a request fails."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable

import pytest
import sentry_sdk
from fastapi import FastAPI
from fastapi import Request
from httpx import ASGITransport
from httpx import AsyncClient
from sentry_sdk.envelope import Envelope
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration

REQUEST_SOURCE = "nightly-export"
CLIENT_ADDRESS = "203.0.113.9"
PROXY_CLIENT_ADDRESS = "198.51.100.23"
REAL_IP_ADDRESS = "198.51.100.24"
COOKIE_VALUE = "cart-cookie-value"
BEARER_VALUE = "bearer-header-value"
# Free of characters a query string encodes, so the scan finds it either way.
QUERY_CUSTOMER = "query-customer-name"
BODY_EMAIL = "body-person@example.com"
BODY_NOTE = "body-note-value"


@pytest.fixture
def sentry_envelopes(start_sentry: Callable[..., list[Envelope]]) -> list[Envelope]:
    """Start Sentry as the API does, recording what it would send."""
    return start_sentry(StarletteIntegration(), FastApiIntegration())


def _failing_app() -> FastAPI:
    application = FastAPI()

    @application.post("/orders/export")
    async def export_orders(request: Request) -> None:
        await request.json()
        client_ip = request.client.host if request.client else None
        logger = logging.getLogger("app.orders")
        # The one JSON string `structlog` renders per line in staging and
        # production.
        logger.warning(
            json.dumps({"event": "order_export_started", "client_ip": client_ip})
        )
        logger.error(
            json.dumps({"event": "order_export_retry_failed", "client_ip": client_ip})
        )
        raise RuntimeError("Order export failed")

    return application


async def test_failed_request_reaches_sentry_without_client_data(
    sentry_envelopes: list[Envelope],
) -> None:
    """A failing request reaches Sentry with its errors and trace.

    The exception and the error it logged each open an issue. The client's
    IPs, cookies, tokens, query string and body stay out, also of the log
    lines it carries.
    """
    transport = ASGITransport(
        app=_failing_app(),
        raise_app_exceptions=False,
        client=(CLIENT_ADDRESS, 50000),
    )
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.post(
            f"/orders/export?customer={QUERY_CUSTOMER}",
            headers={
                "X-Request-Source": REQUEST_SOURCE,
                "X-Forwarded-For": PROXY_CLIENT_ADDRESS,
                "X-Real-IP": REAL_IP_ADDRESS,
                # A name outside the SDK's built-in denylist, so only the
                # `cookies` setting keeps the value out.
                "Cookie": f"cart={COOKIE_VALUE}",
                "Authorization": f"Bearer {BEARER_VALUE}",
            },
            json={"email": BODY_EMAIL, "note": BODY_NOTE},
        )
    sentry_sdk.flush()

    items = [
        (item.type, json.loads(item.get_bytes()))
        for envelope in sentry_envelopes
        for item in envelope.items
    ]
    events = [payload for kind, payload in items if kind == "event"]
    (event,) = [payload for payload in events if "exception" in payload]
    logged_errors = [
        payload["logentry"]["message"] for payload in events if "logentry" in payload
    ]
    spans = [payload for kind, payload in items if kind == "span"]
    frames = event["exception"]["values"][0]["stacktrace"]["frames"]
    frames_with_locals = [frame["function"] for frame in frames if "vars" in frame]
    scanned = json.dumps(items)
    leaked = [
        value
        for value in (
            CLIENT_ADDRESS,
            PROXY_CLIENT_ADDRESS,
            REAL_IP_ADDRESS,
            COOKIE_VALUE,
            BEARER_VALUE,
            QUERY_CUSTOMER,
            BODY_EMAIL,
            BODY_NOTE,
        )
        if value in scanned
    ]

    assert (
        response.status_code,
        event["request"]["headers"].get("x-request-source"),
        REQUEST_SOURCE in json.dumps(spans),
        "order_export_started" in json.dumps(event["breadcrumbs"]),
        ["order_export_retry_failed" in message for message in logged_errors],
        frames_with_locals,
        leaked,
    ) == (500, REQUEST_SOURCE, True, True, [True], [], [])
