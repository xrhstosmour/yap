"""Tests the repair that runs before usernames turn unique over all rows.

While a deleted account freed its username, a live one could take it. The
unique index refuses both rows, so the migration has to settle who keeps it.
"""

from __future__ import annotations

import importlib.util
from datetime import UTC
from datetime import datetime
from pathlib import Path

import pytest
from sqlmodel import text
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.tenant import system_context
from app.models.user import User
from app.repositories.user_repository import UserRepository

MIGRATION = next(
    (Path(__file__).resolve().parents[2] / "migrations" / "versions").glob(
        "*_keep_deleted_usernames_reserved.py"
    )
)


def _repair() -> str:
    """The statement the migration runs on the rows that already exist."""
    specification = importlib.util.spec_from_file_location("reserve", MIGRATION)
    assert specification is not None
    assert specification.loader is not None
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module.CLEAR_REUSED_USERNAMES


class TestClearReusedUsernames:
    """Who keeps a username that two rows hold."""

    @pytest.fixture
    def anyio_backend(self) -> str:
        return "asyncio"

    async def _user(
        self,
        session: AsyncSession,
        name: str,
        username: str,
        deleted_at: datetime | None = None,
    ) -> User:
        user = await UserRepository(session).create_user(
            email=f"{name}@example.com", password_hash="hash", username=username
        )
        user.deleted_at = deleted_at
        session.add(user)
        await session.flush()
        return user

    @pytest.mark.anyio
    async def test_the_live_account_or_the_last_deleted_one_keeps_it(
        self, session: AsyncSession
    ) -> None:
        # Back to the state before the migration, rolled back with the test.
        await session.execute(text("DROP INDEX uq_users_username_normalized"))
        march = datetime(2026, 3, 1, tzinfo=UTC)
        april = datetime(2026, 4, 1, tzinfo=UTC)
        with system_context():
            replaced = await self._user(session, "replaced", "Anna", march)
            live = await self._user(session, "live", "anna")
            older = await self._user(session, "older", "Dana", march)
            newer = await self._user(session, "newer", "dana", april)
            alone = await self._user(session, "alone", "erin", march)

            await session.execute(text(_repair()))

            for user in (replaced, live, older, newer, alone):
                await session.refresh(user)

        assert (replaced.username, replaced.username_normalized) == (None, None)
        assert live.username == "anna"
        assert (older.username, older.username_normalized) == (None, None)
        assert newer.username == "dana"
        assert alone.username == "erin"
