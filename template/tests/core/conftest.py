"""Fixtures shared by the `tests/core` tests."""

from __future__ import annotations

from collections.abc import Callable
from collections.abc import Iterator
from typing import Any

import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.integrations import Integration
from sentry_sdk.transport import Transport

from app.core.sentry import _sentry_options


class _RecordingTransport(Transport):
    """Keeps every envelope in memory instead of sending it."""

    def __init__(self, envelopes: list[Envelope]) -> None:
        super().__init__()
        self.envelopes = envelopes

    def capture_envelope(self, envelope: Envelope) -> None:
        self.envelopes.append(envelope)


@pytest.fixture
def start_sentry() -> Iterator[Callable[..., list[Envelope]]]:
    """Start Sentry with the app's options, recording what it would send.

    The returned function takes the integrations a test adds and returns the
    list the envelopes land in.
    """

    def start(*integrations: Integration) -> list[Envelope]:
        envelopes: list[Envelope] = []
        options: dict[str, Any] = _sentry_options("https://public@sentry.example.com/1")
        options["integrations"] += integrations
        sentry_sdk.init(
            **options,
            transport=_RecordingTransport(envelopes),
            default_integrations=False,
            auto_enabling_integrations=False,
        )
        return envelopes

    yield start
    sentry_sdk.get_global_scope().set_client(None)
