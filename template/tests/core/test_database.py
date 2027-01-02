"""Tests for database module: init, close, session factory, URI, and routing."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sqlalchemy import event
from sqlalchemy import make_url
from sqlmodel import create_engine
from sqlmodel import text
from sqlmodel.ext.asyncio.session import AsyncSession

# init_db


class TestInitDb:
    """Tests for init_db engine connection."""

    @pytest.mark.anyio
    async def test_init_db_connects_and_pings(self) -> None:
        """init_db opens a connection and executes SELECT 1."""
        from app.database import init_db

        mock_conn = AsyncMock()
        mock_ctx = MagicMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_ctx.__aexit__ = AsyncMock(return_value=None)
        mock_engine = MagicMock()
        mock_engine.connect.return_value = mock_ctx

        with patch("app.database.async_engine", mock_engine):
            await init_db()

        mock_engine.connect.assert_called_once()
        mock_conn.execute.assert_awaited_once()


class TestSessionTimeZone:
    """Every engine reads dates in UTC, whatever the server is set to."""

    @pytest.mark.anyio
    async def test_a_database_in_another_zone_is_still_read_in_utc(
        self, test_database: str
    ) -> None:
        """Without this a late evening row is grouped into the next day."""
        from app.database import async_engine
        from app.database import celery_engine
        from app.database import sync_engine

        name = make_url(test_database).database

        def use_test_database(
            _dialect: Any, _record: Any, _arguments: Any, parameters: dict[str, Any]
        ) -> None:
            """Send the app's own engines to this worker's database."""
            parameters["dbname"] = name

        engines = [async_engine.sync_engine, celery_engine.sync_engine, sync_engine]
        administrator = create_engine(test_database, isolation_level="AUTOCOMMIT")
        # Connections opened earlier would not go through the listener.
        await async_engine.dispose()
        sync_engine.dispose()
        for engine in engines:
            event.listen(engine, "do_connect", use_test_database)
        try:
            with administrator.connect() as connection:
                connection.execute(
                    text(f"ALTER DATABASE \"{name}\" SET timezone TO 'Asia/Tokyo'")
                )
            administrator.dispose()
            zones = []
            for async_app_engine in (async_engine, celery_engine):
                async with async_app_engine.connect() as async_connection:
                    zones.append(await async_connection.scalar(text("SHOW timezone")))
            with sync_engine.connect() as connection:
                zones.append(connection.scalar(text("SHOW timezone")))
            with administrator.connect() as connection:
                default = connection.scalar(text("SHOW timezone"))
        finally:
            with administrator.connect() as connection:
                connection.execute(text(f'ALTER DATABASE "{name}" RESET timezone'))
            for engine in engines:
                event.remove(engine, "do_connect", use_test_database)
            administrator.dispose()
            await async_engine.dispose()
            sync_engine.dispose()

        assert default == "Asia/Tokyo"
        assert zones == ["UTC", "UTC", "UTC"]


# close_db


class TestCloseDb:
    """Tests for close_db engine disposal."""

    @pytest.mark.anyio
    async def test_close_db_disposes_engine(self) -> None:
        """close_db calls dispose on the async engine."""
        from app.database import close_db

        mock_engine = MagicMock()
        mock_engine.dispose = AsyncMock()

        with patch("app.database.async_engine", mock_engine):
            await close_db()

        mock_engine.dispose.assert_awaited_once()


# get_async_session


class TestGetAsyncSession:
    """Tests for the get_async_session FastAPI dependency."""

    @pytest.mark.anyio
    async def test_get_async_session_yields_and_commits_and_closes(self) -> None:
        """get_async_session yields a session, commits, and closes it."""
        from app.database import get_async_session

        mock_session = AsyncMock()
        mock_ctx = MagicMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_session)
        mock_ctx.__aexit__ = AsyncMock(return_value=None)
        mock_factory = MagicMock(return_value=mock_ctx)

        with patch("app.database.async_session_factory", mock_factory):
            async for session in get_async_session():
                assert session is mock_session

        mock_session.commit.assert_awaited_once()
        mock_session.close.assert_awaited_once()

    @pytest.mark.anyio
    async def test_get_async_session_rolls_back_on_exception(self) -> None:
        """get_async_session rolls back when the caller sends an exception.

        FastAPI dependency injection sends exceptions back into the
        generator via ``athrow()`` so the ``except Exception`` handler
        inside ``get_async_session`` can call ``session.rollback()``.
        """
        from app.database import get_async_session

        mock_session = AsyncMock()
        mock_ctx = MagicMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_session)
        mock_ctx.__aexit__ = AsyncMock(return_value=None)
        mock_factory = MagicMock(return_value=mock_ctx)

        with patch("app.database.async_session_factory", mock_factory):
            gen = get_async_session()
            await gen.__anext__()

            # Simulate FastAPI sending the handler exception back into the
            # dependency generator so rollback + close run.
            with pytest.raises(ValueError, match="boom"):
                await gen.athrow(ValueError("boom"))

        mock_session.rollback.assert_awaited_once()
        mock_session.close.assert_awaited_once()


# DATABASE_URI


class TestDatabaseURI:
    """Tests for DATABASE_URI construction from settings."""

    def test_database_uri_is_built_from_settings(self) -> None:
        """DATABASE_URI includes host, database, port, and user from settings."""
        from app.core.settings import Settings

        s = Settings(
            SECRET_KEY="test-secret-key-for-testing-only",
            POSTGRESQL_PASSWORD="test-password",
            FIRST_SUPERUSER_PASSWORD="test-password",
            RABBITMQ_PASSWORD="test-password",
            REDIS_PASSWORD="test",
            CRYPTO_KEY="test-crypto-key",
            GOOGLE_CLIENT_SECRET="test-secret",
            SMTP_PASSWORD="test-smtp-pass",
            STORAGE_SECRET_KEY="test-storage-key",
            POSTGRESQL_USER="myuser",
            POSTGRESQL_DATABASE="mydb",
            POSTGRESQL_SERVER="myhost",
            POSTGRESQL_PORT=5433,
        )

        uri = str(s.DATABASE_URI)
        assert "myhost" in uri
        assert "5433" in uri
        assert "mydb" in uri
        assert "myuser" in uri

    def test_database_uri_defaults_use_localhost(self) -> None:
        """DATABASE_URI defaults to localhost:5432/testdb."""
        from app.core.settings import settings

        uri = str(settings.DATABASE_URI)
        assert "localhost" in uri
        assert "5432" in uri
        # The database name and credentials depend on .env / settings defaults.
        # We verify that the URI points at the correct host and port.
        assert "://" in uri and "localhost" in uri and "5432" in uri

    @pytest.mark.parametrize(
        "password",
        ["pa/ss", "pa#ss", "pa?ss", "pa%ss", "p@ss", "p:ss", "pa ss"],
    )
    def test_database_uri_survives_a_password_with_reserved_characters(
        self, password: str
    ) -> None:
        """A reserved character in the password must not break the URL.

        `PostgresDsn.build` escapes `@` and `:` but interpolates `/`, `#`,
        `?` and `%` raw. The first three failed URL parsing outright, so the
        application could not start at all, and `%` produced a malformed
        escape that decoded to something other than the real password.

        Args:
            password: A password holding one reserved character.
        """
        from urllib.parse import unquote

        from app.core.settings import Settings

        s = Settings(
            SECRET_KEY="test-secret-key-for-testing-only",
            POSTGRESQL_PASSWORD=password,
            FIRST_SUPERUSER_PASSWORD="test-password",
            RABBITMQ_PASSWORD="test-password",
            REDIS_PASSWORD="test",
            CRYPTO_KEY="test-crypto-key",
            GOOGLE_CLIENT_SECRET="test-secret",
            SMTP_PASSWORD="test-smtp-pass",
            STORAGE_SECRET_KEY="test-storage-key",
            POSTGRESQL_USER="myuser",
            POSTGRESQL_DATABASE="mydb",
            POSTGRESQL_SERVER="myhost",
            POSTGRESQL_PORT=5433,
        )

        uri = str(s.DATABASE_URI)
        userinfo = uri.split("//", 1)[1].split("@" + "myhost")[0]
        assert unquote(userinfo.split(":", 1)[1]) == password
        assert "myhost" in uri
        assert "mydb" in uri

    def test_database_uri_is_usable_as_an_alembic_option(self) -> None:
        """The built URL must survive `Config.set_main_option`.

        Alembic writes it through configparser, which reads a bare `%` as
        the start of an interpolation. Percent-encoding the password, which
        any reserved character now triggers, made every migration die with
        `ValueError: invalid interpolation syntax`.
        """
        from alembic.config import Config

        from app.core.settings import Settings

        s = Settings(
            SECRET_KEY="test-secret-key-for-testing-only",
            POSTGRESQL_PASSWORD="pa/ss",
            FIRST_SUPERUSER_PASSWORD="test-password",
            RABBITMQ_PASSWORD="test-password",
            REDIS_PASSWORD="test",
            CRYPTO_KEY="test-crypto-key",
            GOOGLE_CLIENT_SECRET="test-secret",
            SMTP_PASSWORD="test-smtp-pass",
            STORAGE_SECRET_KEY="test-storage-key",
            POSTGRESQL_USER="myuser",
            POSTGRESQL_DATABASE="mydb",
            POSTGRESQL_SERVER="myhost",
            POSTGRESQL_PORT=5433,
        )

        url = str(s.DATABASE_URI)
        assert "%" in url, "the encoded password should carry a percent escape"

        # The raw URL is what `migrations/env.py` used to hand over.
        with pytest.raises(ValueError, match="interpolation"):
            Config().set_main_option("sqlalchemy.url", url)

        # Doubling it, as `migrations/env.py` now does, reads back unchanged.
        config = Config()
        config.set_main_option("sqlalchemy.url", url.replace("%", "%%"))
        assert config.get_main_option("sqlalchemy.url") == url

    def test_database_uri_includes_ssl_query_params(self) -> None:
        """DATABASE_URI appends sslmode and other SSL query parameters."""
        from app.core.settings import Settings

        s = Settings(
            SECRET_KEY="test-secret-key-for-testing-only",
            POSTGRESQL_PASSWORD="test-password",
            FIRST_SUPERUSER_PASSWORD="test-password",
            RABBITMQ_PASSWORD="test-password",
            REDIS_PASSWORD="test",
            CRYPTO_KEY="test-crypto-key",
            GOOGLE_CLIENT_SECRET="test-secret",
            SMTP_PASSWORD="test-smtp-pass",
            STORAGE_SECRET_KEY="test-storage-key",
            POSTGRESQL_USER="ssluser",
            POSTGRESQL_DATABASE="ssldb",
            POSTGRESQL_SERVER="sslhost",
            POSTGRESQL_PORT=5432,
            POSTGRESQL_SSL_MODE="require",
            POSTGRESQL_SSL_CA="/path/to/ca.pem",
            POSTGRESQL_SSL_CERT="/path/to/cert.pem",
            POSTGRESQL_SSL_KEY="/path/to/key.pem",
        )

        uri = str(s.DATABASE_URI)
        assert "sslmode=require" in uri
        assert "sslrootcert=/path/to/ca.pem" in uri
        assert "sslcert=/path/to/cert.pem" in uri
        assert "sslkey=/path/to/key.pem" in uri


# AsyncSessionFactory


class TestAsyncSessionFactory:
    """Tests for the async_session_factory configuration."""

    def test_async_session_factory_uses_async_session_class(self) -> None:
        """async_session_factory is configured with class_=AsyncSession."""
        from sqlmodel.ext.asyncio.session import AsyncSession

        from app.database import async_session_factory

        # The factory's class is AsyncSession, not the default AsyncSession.
        assert async_session_factory.class_ is AsyncSession

    def test_async_session_factory_expire_on_commit_is_false(self) -> None:
        """async_session_factory does not expire objects on commit."""
        from app.database import async_session_factory

        assert async_session_factory.kw["expire_on_commit"] is False

    def test_async_session_factory_autoflush_is_false(self) -> None:
        """async_session_factory has autoflush disabled."""
        from app.database import async_session_factory

        assert async_session_factory.kw["autoflush"] is False


# CelerySessionFactory


class TestCelerySessionFactory:
    """Tests for the celery_session_factory/celery_engine configuration.

    Celery tasks run each unit of work inside its own `asyncio.run()`, a
    fresh event loop per task. A pooled connection checked out under one
    loop is unusable once that loop closes, so the Celery engine must use
    `NullPool` instead of the app's pooled `async_engine`.
    """

    def test_celery_engine_uses_null_pool(self) -> None:
        """celery_engine does not pool connections across event loops."""
        from sqlalchemy.pool import NullPool

        from app.database import celery_engine

        assert isinstance(celery_engine.pool, NullPool)

    def test_celery_session_factory_uses_async_session_class(self) -> None:
        """celery_session_factory is configured with class_=AsyncSession."""
        from sqlmodel.ext.asyncio.session import AsyncSession

        from app.database import celery_session_factory

        assert celery_session_factory.class_ is AsyncSession

    def test_celery_session_factory_expire_on_commit_is_false(self) -> None:
        """celery_session_factory does not expire objects on commit."""
        from app.database import celery_session_factory

        assert celery_session_factory.kw["expire_on_commit"] is False

    def test_celery_session_factory_bound_to_celery_engine(self) -> None:
        """celery_session_factory is bound to celery_engine, not async_engine."""
        from app.database import async_engine
        from app.database import celery_engine
        from app.database import celery_session_factory

        assert celery_session_factory.kw["bind"] is celery_engine
        assert celery_session_factory.kw["bind"] is not async_engine


# Pool timeout configuration
# --------------------------


class TestPoolTimeout:
    """Tests that pool_timeout is threaded through from settings, not hardcoded."""

    def test_async_engine_pool_timeout_from_settings(self) -> None:
        """async_engine's pool_timeout matches settings.DATABASE_POOL_TIMEOUT."""
        from app.core.settings import settings
        from app.database import async_engine

        assert async_engine.pool._timeout == settings.DATABASE_POOL_TIMEOUT

    def test_additional_async_engine_pool_timeout_from_settings(self) -> None:
        """The additional engine's pool_timeout matches DATABASE_POOL_TIMEOUT.

        The additional database is off unless a name is configured, so the
        engine only exists in a process started with one. Asserted in a
        subprocess rather than by reloading `app.database` here, because
        reloading swaps the module-level session factories that the fixtures
        in this session are already bound to.
        """
        import os
        import subprocess
        import sys

        script = (
            "from app.core.settings import settings\n"
            "from app.database import additional_async_engine\n"
            "assert additional_async_engine is not None\n"
            "assert (\n"
            "    additional_async_engine.pool._timeout\n"
            "    == settings.DATABASE_POOL_TIMEOUT\n"
            ")\n"
            "print('ok')\n"
        )
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True,
            text=True,
            env={**os.environ, "POSTGRESQL_ADDITIONAL_DATABASE": "pool_timeout_probe"},
            check=False,
        )

        assert result.returncode == 0, result.stderr
        assert "ok" in result.stdout


# Additional database gating
# ---------------------------


class TestAdditionalDatabaseGating:
    """Tests that the additional database engine is only created when configured."""

    def test_additional_database_disabled_by_default(self) -> None:
        """ADDITIONAL_DATABASE_ENABLED is False until a database name is set.

        The feature is opt-in. A non-empty default would point the second
        engine at a database nothing provisions, and every start would log a
        connection failure for a feature the project never asked for.
        """
        from app.database import ADDITIONAL_DATABASE_ENABLED

        assert ADDITIONAL_DATABASE_ENABLED is False

    def test_additional_engines_absent_by_default(self) -> None:
        """The additional engine/session-factory attributes stay None."""
        from app.database import additional_async_engine
        from app.database import additional_async_session_factory
        from app.database import additional_sync_engine
        from app.database import additional_sync_session_factory

        assert additional_async_engine is None
        assert additional_async_session_factory is None
        assert additional_sync_engine is None
        assert additional_sync_session_factory is None

    @pytest.mark.anyio
    async def test_get_async_session_raises_when_additional_disabled(self) -> None:
        """get_async_session raises RuntimeError for additional mode when disabled."""
        from unittest.mock import patch

        from app.database import ADDITIONAL_DATABASE_MODE
        from app.database import database_mode_variable
        from app.database import get_async_session

        token = database_mode_variable.set(ADDITIONAL_DATABASE_MODE)
        try:
            with patch("app.database.additional_async_session_factory", None):
                with pytest.raises(
                    RuntimeError, match="POSTGRESQL_ADDITIONAL_DATABASE"
                ):
                    async for _ in get_async_session():
                        pass
        finally:
            database_mode_variable.reset(token)

    def test_get_additional_sync_session_raises_when_disabled(self) -> None:
        """get_additional_sync_session raises RuntimeError when disabled."""
        from unittest.mock import patch

        from app.database import get_additional_sync_session

        with patch("app.database.additional_sync_session_factory", None):
            with pytest.raises(RuntimeError, match="POSTGRESQL_ADDITIONAL_DATABASE"):
                next(get_additional_sync_session())

    @pytest.mark.anyio
    async def test_init_db_skips_additional_engine_when_none(self) -> None:
        """init_db only connects to the main engine when the additional one is None."""
        from unittest.mock import AsyncMock
        from unittest.mock import MagicMock
        from unittest.mock import patch

        from app.database import init_db

        main_conn = AsyncMock()
        main_ctx = MagicMock()
        main_ctx.__aenter__ = AsyncMock(return_value=main_conn)
        main_ctx.__aexit__ = AsyncMock(return_value=None)
        mock_main = MagicMock()
        mock_main.connect.return_value = main_ctx

        with (
            patch("app.database.async_engine", mock_main),
            patch("app.database.additional_async_engine", None),
        ):
            await init_db()

        mock_main.connect.assert_called_once()

    @pytest.mark.anyio
    async def test_close_db_skips_additional_engines_when_none(self) -> None:
        """close_db only disposes the main engines when the additional ones are None."""
        from unittest.mock import AsyncMock
        from unittest.mock import MagicMock
        from unittest.mock import patch

        from app.database import close_db

        mock_main = MagicMock()
        mock_main.dispose = AsyncMock()
        mock_sync_main = MagicMock()

        with (
            patch("app.database.async_engine", mock_main),
            patch("app.database.additional_async_engine", None),
            patch("app.database.sync_engine", mock_sync_main),
            patch("app.database.additional_sync_engine", None),
        ):
            await close_db()

        mock_main.dispose.assert_awaited_once()
        mock_sync_main.dispose.assert_called_once()


# lifespan (from app.main – may not be available until the template is rendered)

import sys  # noqa: E402

_main_stub_modules: dict[str, MagicMock] = {
    "app.core.telemetry": MagicMock(),
}
for _m_name, _m_value in _main_stub_modules.items():
    if _m_name not in sys.modules:
        sys.modules[_m_name] = _m_value

try:
    from app.main import lifespan  # noqa: E402
except ImportError:
    lifespan = None  # type: ignore[assignment]


@pytest.mark.skipif(
    lifespan is None,
    reason="app.main module not available (template not rendered)",
)
class TestLifespan:
    """Tests for the lifespan() context manager that handles DB lifecycle."""

    @pytest.mark.anyio
    async def test_lifespan_initializes_and_closes_db(self) -> None:
        """lifespan calls init_db and init_redis on startup and close_db + close_redis on shutdown."""
        mock_app = MagicMock()

        with (
            patch("app.main.init_db", new_callable=AsyncMock) as mock_init,
            patch("app.main.init_redis", new_callable=AsyncMock) as mock_redis_init,
            patch(
                "app.main.start_broadcast_relay", new_callable=AsyncMock
            ) as mock_relay_start,
            patch("app.main.close_db", new_callable=AsyncMock) as mock_close,
            patch("app.main.close_redis", new_callable=AsyncMock) as mock_redis_close,
            patch(
                "app.main.stop_broadcast_relay", new_callable=AsyncMock
            ) as mock_relay_stop,
            patch("app.main.setup_logging"),
        ):
            # Telemetry needs no patch: FastAPI instruments itself and the
            # lifespan no longer sets anything up.
            async with lifespan(mock_app):
                pass

        mock_init.assert_awaited_once()
        mock_redis_init.assert_awaited_once()
        mock_relay_start.assert_awaited_once()
        mock_close.assert_awaited_once()
        mock_redis_close.assert_awaited_once()
        mock_relay_stop.assert_awaited_once()

    @pytest.mark.anyio
    async def test_lifespan_handles_init_db_failure(self) -> None:
        """lifespan catches init_db failure and still runs shutdown hooks."""
        mock_app = MagicMock()

        with (
            patch(
                "app.main.init_db",
                new_callable=AsyncMock,
                side_effect=Exception("DB connection failed"),
            ) as mock_init,
            patch("app.main.init_redis", new_callable=AsyncMock) as mock_redis_init,
            patch("app.main.start_broadcast_relay", new_callable=AsyncMock),
            patch("app.main.close_db", new_callable=AsyncMock) as mock_close,
            patch("app.main.close_redis", new_callable=AsyncMock) as mock_redis_close,
            patch("app.main.stop_broadcast_relay", new_callable=AsyncMock),
            patch("app.main.setup_logging"),
        ):
            # lifespan must not propagate the init_db error.
            async with lifespan(mock_app):
                pass

        mock_init.assert_awaited_once()
        mock_redis_init.assert_awaited_once()
        # Shutdown hooks must still execute.
        mock_close.assert_awaited_once()
        mock_redis_close.assert_awaited_once()

    @pytest.mark.anyio
    @pytest.mark.usefixtures("production_logging")
    async def test_database_down_at_startup_reports_one_error_with_its_stack_trace(
        self, start_sentry: Callable[..., list[Envelope]]
    ) -> None:
        """A main database that refuses the app as it starts sends Sentry one
        error, which carries the exception and its stack trace."""
        envelopes = start_sentry()
        refused = ConnectionError("the database refused the connection")
        engine = MagicMock()
        engine.connect.side_effect = refused

        with (
            patch("app.database.async_engine", engine),
            patch("app.database.additional_async_engine", None),
            patch("app.main.read_ceiling", new_callable=AsyncMock, side_effect=refused),
            patch("app.main.init_redis", new_callable=AsyncMock),
            patch("app.main.start_broadcast_relay", new_callable=AsyncMock),
            patch("app.main.stop_broadcast_relay", new_callable=AsyncMock),
            patch("app.main.close_db", new_callable=AsyncMock),
            patch("app.main.close_redis", new_callable=AsyncMock),
        ):
            async with lifespan(MagicMock()):
                pass
        sentry_sdk.flush()

        events = [
            json.loads(item.get_bytes())
            for envelope in envelopes
            for item in envelope.items
            if item.type == "event"
        ]
        assert [
            [
                (exception["type"], "stacktrace" in exception)
                for exception in event.get("exception", {}).get("values", [])
            ]
            for event in events
        ] == [[("ConnectionError", True)]]


# Multi-database engine routing
# -----------------------------


class TestAdditionalDatabaseURI:
    """Tests for ADDITIONAL_DATABASE_URI construction from settings."""

    def test_additional_database_uri_is_built_from_settings(self) -> None:
        """ADDITIONAL_DATABASE_URI includes host, database, port, and user."""
        from app.core.settings import Settings

        s = Settings(
            SECRET_KEY="test-secret-key-for-testing-only",
            POSTGRESQL_PASSWORD="test-password",
            FIRST_SUPERUSER_PASSWORD="test-password",
            RABBITMQ_PASSWORD="test-password",
            REDIS_PASSWORD="test",
            CRYPTO_KEY="test-crypto-key",
            GOOGLE_CLIENT_SECRET="test-secret",
            SMTP_PASSWORD="test-smtp-pass",
            STORAGE_SECRET_KEY="test-storage-key",
            POSTGRESQL_USER="myuser",
            POSTGRESQL_ADDITIONAL_DATABASE="my_additional_db",
            POSTGRESQL_SERVER="myhost",
            POSTGRESQL_PORT=5433,
        )

        uri = str(s.ADDITIONAL_DATABASE_URI)
        assert "myhost" in uri
        assert "5433" in uri
        assert "my_additional_db" in uri
        assert "myuser" in uri
        assert "+psycopg" in uri

    def test_additional_database_defaults_to_empty(self) -> None:
        """POSTGRESQL_ADDITIONAL_DATABASE is empty unless the project sets it.

        This is the value `ADDITIONAL_DATABASE_ENABLED` reads, so the default
        is what keeps the second engine from being built at import time.
        """
        from app.core.settings import Settings

        s = Settings(
            SECRET_KEY="test-secret-key-for-testing-only",
            POSTGRESQL_PASSWORD="test-password",
            FIRST_SUPERUSER_PASSWORD="test-password",
            RABBITMQ_PASSWORD="test-password",
            REDIS_PASSWORD="test",
            CRYPTO_KEY="test-crypto-key",
            GOOGLE_CLIENT_SECRET="test-secret",
            SMTP_PASSWORD="test-smtp-pass",
            STORAGE_SECRET_KEY="test-storage-key",
        )

        assert s.POSTGRESQL_ADDITIONAL_DATABASE == ""


class TestDatabaseModeVariable:
    """Tests for database_mode_variable contextvar."""

    @pytest.mark.anyio
    async def test_default_routes_to_main_factory(self) -> None:
        """get_async_session uses the main factory when mode is empty."""
        from app.database import get_async_session

        mock_session = AsyncMock()
        mock_main_ctx = MagicMock()
        mock_main_ctx.__aenter__ = AsyncMock(return_value=mock_session)
        mock_main_ctx.__aexit__ = AsyncMock(return_value=None)
        mock_main_factory = MagicMock(return_value=mock_main_ctx)

        with (
            patch("app.database.async_session_factory", mock_main_factory),
            patch("app.database.additional_async_session_factory", MagicMock()),
        ):
            async for session in get_async_session():
                assert session is mock_session

        mock_main_factory.assert_called_once()

    @pytest.mark.anyio
    async def test_additional_mode_routes_to_additional_factory(self) -> None:
        """get_async_session uses the additional factory when mode is set."""
        from app.database import ADDITIONAL_DATABASE_MODE
        from app.database import database_mode_variable
        from app.database import get_async_session

        mock_session = AsyncMock(spec=AsyncSession)
        mock_additional_ctx = MagicMock()
        mock_additional_ctx.__aenter__ = AsyncMock(return_value=mock_session)
        mock_additional_ctx.__aexit__ = AsyncMock(return_value=None)
        mock_additional_factory = MagicMock(return_value=mock_additional_ctx)

        token = database_mode_variable.set(ADDITIONAL_DATABASE_MODE)
        try:
            with (
                patch("app.database.async_session_factory", MagicMock()),
                patch(
                    "app.database.additional_async_session_factory",
                    mock_additional_factory,
                ),
            ):
                async for session in get_async_session():
                    assert session is mock_session

            mock_additional_factory.assert_called_once()
        finally:
            database_mode_variable.reset(token)


class TestInitDatabaseMultiEngine:
    """Tests for init_db with both engines."""

    @pytest.mark.anyio
    async def test_init_db_connects_to_both_engines(self) -> None:
        """init_db connects and pings both main and additional engines."""
        from app.database import init_db

        main_conn = AsyncMock()
        main_ctx = MagicMock()
        main_ctx.__aenter__ = AsyncMock(return_value=main_conn)
        main_ctx.__aexit__ = AsyncMock(return_value=None)

        additional_conn = AsyncMock()
        additional_ctx = MagicMock()
        additional_ctx.__aenter__ = AsyncMock(return_value=additional_conn)
        additional_ctx.__aexit__ = AsyncMock(return_value=None)

        mock_main = MagicMock()
        mock_main.connect.return_value = main_ctx
        mock_additional = MagicMock()
        mock_additional.connect.return_value = additional_ctx

        with (
            patch("app.database.async_engine", mock_main),
            patch("app.database.additional_async_engine", mock_additional),
        ):
            await init_db()

        mock_main.connect.assert_called_once()
        mock_additional.connect.assert_called_once()
        main_conn.execute.assert_awaited_once()
        additional_conn.execute.assert_awaited_once()

    @pytest.mark.anyio
    @pytest.mark.usefixtures("production_logging")
    async def test_an_unreachable_additional_database_warns_and_startup_goes_on(
        self,
        start_sentry: Callable[..., list[Envelope]],
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        """An additional database that is not provisioned yet lets the app start,
        with a warning that sends Sentry no event."""
        from app.database import init_db

        envelopes = start_sentry()
        main_conn = AsyncMock()
        main_ctx = MagicMock()
        main_ctx.__aenter__ = AsyncMock(return_value=main_conn)
        main_ctx.__aexit__ = AsyncMock(return_value=None)

        mock_main = MagicMock()
        mock_main.connect.return_value = main_ctx
        mock_additional = MagicMock()
        mock_additional.connect.side_effect = Exception("additional DB down")

        with (
            patch("app.database.async_engine", mock_main),
            patch("app.database.additional_async_engine", mock_additional),
        ):
            await init_db()
        sentry_sdk.flush()

        assert (
            [
                record.levelname
                for record in caplog.records
                if record.name == "database" and record.levelno > logging.INFO
            ],
            [item.type for envelope in envelopes for item in envelope.items],
        ) == (["WARNING"], [])

    @pytest.mark.anyio
    async def test_init_db_main_failure_is_fatal(self) -> None:
        """init_db raises when the main engine fails to connect."""
        from app.database import init_db

        mock_main = MagicMock()
        mock_main.connect.side_effect = Exception("main DB down")
        mock_additional = MagicMock()

        with (
            patch("app.database.async_engine", mock_main),
            patch("app.database.additional_async_engine", mock_additional),
        ):
            with pytest.raises(Exception, match="main DB down"):
                await init_db()

        mock_main.connect.assert_called_once()


class TestCloseDatabaseMultiEngine:
    """Tests for close_db with both engines."""

    @pytest.mark.anyio
    async def test_close_db_disposes_both_async_engines(self) -> None:
        """close_db disposes both main and additional async engines."""
        from app.database import close_db

        mock_main = MagicMock()
        mock_main.dispose = AsyncMock()
        mock_additional = MagicMock()
        mock_additional.dispose = AsyncMock()
        mock_sync_main = MagicMock()
        mock_sync_additional = MagicMock()

        with (
            patch("app.database.async_engine", mock_main),
            patch("app.database.additional_async_engine", mock_additional),
            patch("app.database.sync_engine", mock_sync_main),
            patch("app.database.additional_sync_engine", mock_sync_additional),
        ):
            await close_db()

        mock_main.dispose.assert_awaited_once()
        mock_additional.dispose.assert_awaited_once()
        mock_sync_main.dispose.assert_called_once()
        mock_sync_additional.dispose.assert_called_once()


class TestCreateTablesMultiEngine:
    """Tests for create_tables with both engines."""

    @pytest.mark.anyio
    async def test_create_tables_runs_on_both_engines(self) -> None:
        """create_tables creates tables on both main and additional engines."""
        from app.database import create_tables

        mock_conn = MagicMock()
        mock_conn.run_sync = AsyncMock()
        mock_begin_ctx = MagicMock()
        mock_begin_ctx.__aenter__ = AsyncMock(return_value=mock_conn)
        mock_begin_ctx.__aexit__ = AsyncMock(return_value=None)

        mock_main = MagicMock()
        mock_main.begin.return_value = mock_begin_ctx
        mock_additional = MagicMock()
        mock_additional.begin.return_value = mock_begin_ctx

        with (
            patch("app.database.async_engine", mock_main),
            patch("app.database.additional_async_engine", mock_additional),
        ):
            await create_tables()

        mock_main.begin.assert_called_once()
        mock_additional.begin.assert_called_once()
        mock_conn.run_sync.assert_called()

    @pytest.mark.anyio
    async def test_create_tables_additional_failure_non_fatal(self) -> None:
        """create_tables does not raise when the additional engine fails."""
        from app.database import create_tables

        main_conn = MagicMock()
        main_conn.run_sync = AsyncMock()
        main_ctx = MagicMock()
        main_ctx.__aenter__ = AsyncMock(return_value=main_conn)
        main_ctx.__aexit__ = AsyncMock(return_value=None)

        mock_main = MagicMock()
        mock_main.begin.return_value = main_ctx
        mock_additional = MagicMock()
        mock_additional.begin.side_effect = Exception("additional tables failed")

        with (
            patch("app.database.async_engine", mock_main),
            patch("app.database.additional_async_engine", mock_additional),
        ):
            await create_tables()

        mock_main.begin.assert_called_once()
        mock_additional.begin.assert_called_once()


class TestGetAdditionalSyncSession:
    """Tests for get_additional_sync_session."""

    def test_get_additional_sync_session_yields_and_commits(self) -> None:
        """get_additional_sync_session yields a session, commits, and closes."""
        from app.database import get_additional_sync_session

        mock_session = MagicMock()
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_session)
        mock_ctx.__exit__ = MagicMock(return_value=None)
        mock_factory = MagicMock(return_value=mock_ctx)

        with patch("app.database.additional_sync_session_factory", mock_factory):
            for session in get_additional_sync_session():
                assert session is mock_session

        mock_session.commit.assert_called_once()

    def test_get_additional_sync_session_rolls_back_on_exception(self) -> None:
        """get_additional_sync_session rolls back on exception."""
        from app.database import get_additional_sync_session

        mock_session = MagicMock()
        mock_ctx = MagicMock()
        mock_ctx.__enter__ = MagicMock(return_value=mock_session)
        mock_ctx.__exit__ = MagicMock(return_value=None)
        mock_factory = MagicMock(return_value=mock_ctx)

        with patch("app.database.additional_sync_session_factory", mock_factory):
            gen = get_additional_sync_session()
            next(gen)
            with pytest.raises(ValueError, match="boom"):
                gen.throw(ValueError("boom"))

        mock_session.rollback.assert_called_once()


class TestAdditionalDatabaseModeConstant:
    """Tests for the ADDITIONAL_DATABASE_MODE constant."""

    def test_constant_value(self) -> None:
        """ADDITIONAL_DATABASE_MODE has the expected string value."""
        from app.database import ADDITIONAL_DATABASE_MODE

        assert ADDITIONAL_DATABASE_MODE == "additional"

    def test_database_mode_variable_default(self) -> None:
        """database_mode_variable defaults to empty string."""
        from app.database import database_mode_variable

        assert database_mode_variable.get() == ""
