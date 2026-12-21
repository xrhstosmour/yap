"""Tests for which API requests Sentry traces."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest
import sentry_sdk
from fastapi import APIRouter
from fastapi import FastAPI
from httpx import ASGITransport
from httpx import AsyncClient
from sentry_sdk.envelope import Envelope
from sentry_sdk.integrations.fastapi import FastApiIntegration
from sentry_sdk.integrations.starlette import StarletteIntegration

from app.core.settings import settings

# A caller's trace header with its sampled flag off.
DROPPED_TRACE = "771a43a4192642f0b136d5159a501700-1234567890abcdef-0"


@pytest.fixture
def sentry_envelopes(start_sentry: Callable[..., list[Envelope]]) -> list[Envelope]:
    """Start Sentry as the API does, recording what it would send."""
    return start_sentry(StarletteIntegration(), FastApiIntegration())


def _api() -> FastAPI:
    router = APIRouter(prefix=settings.API_V1_STR)

    @router.get("/ready")
    @router.get("/live")
    @router.get("/health")
    async def probe() -> dict[str, str]:
        return {"status": "ok"}

    @router.get("/orders")
    async def orders() -> list[str]:
        return []

    application = FastAPI()
    application.include_router(router)
    return application


@pytest.mark.parametrize(
    ("path", "headers", "traced"),
    [
        ("/orders", {}, 1),
        ("/orders", {"sentry-trace": DROPPED_TRACE}, 0),
        ("/ready", {}, 0),
        ("/live", {}, 0),
        ("/health", {}, 0),
    ],
    ids=["request", "request-the-caller-dropped", "ready", "live", "health"],
)
async def test_request_is_traced_unless_a_probe_or_dropped_by_its_caller(
    sentry_envelopes: list[Envelope],
    path: str,
    headers: dict[str, str],
    traced: int,
) -> None:
    """A request is traced, except a probe Docker or a load balancer polls, and
    one whose caller dropped its trace."""
    transport = ASGITransport(app=_api())
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        response = await client.get(f"{settings.API_V1_STR}{path}", headers=headers)
    sentry_sdk.flush()

    traces = sum(
        span["is_segment"]
        for envelope in sentry_envelopes
        for item in envelope.items
        if item.type == "span"
        for span in json.loads(item.get_bytes())["items"]
    )
    assert (response.status_code, traces) == (200, traced)
