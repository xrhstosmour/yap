"""Tests the move of every timestamp column to `timestamptz`.

The naive columns held UTC, but a plain cast reads a naive value in the
session's time zone, so on a server set to anything but UTC every stored
time would shift by that offset. Both tests run on a session set to
Athens, which is three hours ahead of UTC in July.
"""

from __future__ import annotations

import importlib.util
from datetime import datetime
from pathlib import Path
from uuid import UUID

import pytest
from alembic.migration import MigrationContext
from alembic.operations import Operations
from sqlalchemy.engine import Connection
from sqlmodel import text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.tenant import Tenant

MIGRATION = next(
    (Path(__file__).resolve().parents[2] / "migrations" / "versions").glob(
        "*_store_timestamps_with_time_zone.py"
    )
)

STORED = datetime(2026, 7, 1, 12, 0)


def _run(connection: Connection, step: str) -> None:
    """Run the migration's `upgrade()` or `downgrade()` against `connection`."""
    specification = importlib.util.spec_from_file_location("timestamps", MIGRATION)
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    module.op = Operations(MigrationContext.configure(connection))
    getattr(module, step)()


async def _tenant(session: AsyncSession, slug: str) -> UUID:
    tenant = Tenant(name="Zone", slug=slug)
    session.add(tenant)
    await session.flush()
    await session.execute(text("SET LOCAL TIME ZONE 'Europe/Athens'"))
    return tenant.id


class TestTimestampsWithTimeZone:
    """What the migration does to times already stored."""

    @pytest.fixture
    def anyio_backend(self) -> str:
        return "asyncio"

    @pytest.mark.anyio
    async def test_upgrade_reads_a_stored_time_as_utc(
        self, session: AsyncSession
    ) -> None:
        tenant_id = await _tenant(session, "zone-upgrade")
        await session.run_sync(lambda sync: _run(sync.connection(), "downgrade"))
        await session.execute(
            text("UPDATE tenants SET created_at = :stored WHERE id = :id"),
            {"stored": STORED, "id": tenant_id},
        )

        await session.run_sync(lambda sync: _run(sync.connection(), "upgrade"))

        result = await session.execute(
            text("SELECT created_at AT TIME ZONE 'UTC' FROM tenants WHERE id = :id"),
            {"id": tenant_id},
        )
        assert result.scalar_one() == STORED

    @pytest.mark.anyio
    async def test_downgrade_writes_the_time_back_in_utc(
        self, session: AsyncSession
    ) -> None:
        tenant_id = await _tenant(session, "zone-downgrade")
        await session.execute(
            text(
                "UPDATE tenants "
                "SET created_at = CAST(:stored AS TIMESTAMP) AT TIME ZONE 'UTC' "
                "WHERE id = :id"
            ),
            {"stored": STORED, "id": tenant_id},
        )

        await session.run_sync(lambda sync: _run(sync.connection(), "downgrade"))

        result = await session.execute(
            text("SELECT created_at FROM tenants WHERE id = :id"), {"id": tenant_id}
        )
        assert result.scalar_one() == STORED
