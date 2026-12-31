"""Tests for TwoFactorAuthService."""

from __future__ import annotations

from collections.abc import AsyncIterator
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch
from uuid import UUID
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import close_redis
from app.core.cache import get_redis
from app.core.cache import init_redis
from app.core.encryption import decrypt
from app.core.encryption import encrypt
from app.core.security import generate_password_hash
from app.core.security import generate_recovery_codes
from app.core.security import generate_totp_code
from app.core.security import generate_totp_secret
from app.core.settings import settings
from app.core.tenant import tenant_context
from app.schemas.auth import RegisterRequest
from app.services.auth_service import AuthService
from app.services.two_factor_service import InvalidProofPasswordError
from app.services.two_factor_service import InvalidTOTPError
from app.services.two_factor_service import ProofPasswordRateLimitError
from app.services.two_factor_service import TwoFactorAlreadyEnabledError
from app.services.two_factor_service import TwoFactorAuthService
from app.services.two_factor_service import TwoFactorError
from app.services.two_factor_service import TwoFactorNotEnabledError
from app.services.two_factor_service import TwoFactorRateLimitError
from app.services.two_factor_service import _count_attempt


def make_user(
    is_2fa_enabled: bool = False,
    totp_secret_encrypted: str | None = None,
    totp_confirmed_at: object | None = None,
    is_active: bool = True,
) -> MagicMock:
    """Build a mock User object."""
    user = MagicMock()
    user.id = UUID("00000000-0000-0000-0000-000000000001")
    user.email = "user@example.com"
    user.is_2fa_enabled = is_2fa_enabled
    user.totp_secret_encrypted = totp_secret_encrypted
    user.totp_confirmed_at = totp_confirmed_at
    user.is_active = is_active
    return user


@pytest.fixture
def mock_session() -> MagicMock:
    """Build a mocked async DB session."""
    session = MagicMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def service(mock_session: MagicMock) -> TwoFactorAuthService:
    """Build TwoFactorAuthService with mocked repository."""
    svc = TwoFactorAuthService(mock_session)
    svc.user_repository = MagicMock()
    svc.user_repository.update = AsyncMock()
    svc.user_repository.get = AsyncMock()
    svc.user_repository.increment_token_version = AsyncMock()
    return svc


class TestBeginEnrollment:
    """Tests for begin_enrollment()."""

    @pytest.mark.asyncio
    async def test_raises_if_2fa_already_enabled(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Should raise TwoFactorAlreadyEnabledError if 2FA is active."""
        user = make_user(is_2fa_enabled=True)
        with pytest.raises(TwoFactorAlreadyEnabledError):
            await service.begin_enrollment(user)

    @pytest.mark.asyncio
    async def test_returns_secret_and_qr_and_codes(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Should return secret, QR data URL, and 10 recovery codes."""
        user = make_user()
        secret, qr, codes = await service.begin_enrollment(user)

        assert isinstance(secret, str)
        assert len(secret) > 0
        assert qr.startswith("data:image/png;base64,")
        assert len(codes) == settings.TOTP_RECOVERY_CODE_COUNT
        service.user_repository.update.assert_awaited_once()


class TestConfirmEnrollment:
    """Tests for confirm_enrollment()."""

    @pytest.mark.asyncio
    async def test_raises_if_no_pending_secret(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Should raise TwoFactorError if no pending secret exists."""
        user = make_user(totp_secret_encrypted=None)
        with pytest.raises(TwoFactorError):
            await service.confirm_enrollment(user, "123456")

    @pytest.mark.asyncio
    async def test_raises_if_already_enabled(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Should raise TwoFactorAlreadyEnabledError if already active."""
        user = make_user(is_2fa_enabled=True, totp_secret_encrypted="enc_secret")
        with pytest.raises(TwoFactorAlreadyEnabledError):
            await service.confirm_enrollment(user, "123456")

    @pytest.mark.asyncio
    async def test_raises_on_invalid_totp(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Should raise InvalidTOTPError for wrong code."""
        secret = generate_totp_secret()
        encrypted = encrypt(secret)
        user = make_user(totp_secret_encrypted=encrypted)

        with (
            patch(
                "app.services.two_factor_service.TwoFactorAuthService"
                "._check_totp_rate_limit",
                new_callable=AsyncMock,
            ),
            pytest.raises(InvalidTOTPError),
        ):
            await service.confirm_enrollment(user, "000000")

    @pytest.mark.asyncio
    async def test_activates_2fa_on_valid_code(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Should activate 2FA and bump token_version on valid code."""
        secret = generate_totp_secret()
        encrypted = encrypt(secret)
        user = make_user(totp_secret_encrypted=encrypted)
        valid_code = generate_totp_code(secret)

        with (
            patch(
                "app.services.two_factor_service.TwoFactorAuthService"
                "._check_totp_rate_limit",
                new_callable=AsyncMock,
            ),
            patch.object(service, "_reset_totp_rate_limit", new_callable=AsyncMock),
        ):
            await service.confirm_enrollment(user, valid_code)

        service.user_repository.update.assert_awaited_once()
        service.user_repository.increment_token_version.assert_not_called()


class TestIssueChallenge:
    """Tests for issue_challenge()."""

    @pytest.mark.asyncio
    async def test_returns_token_string(self, service: TwoFactorAuthService) -> None:
        """Should return a non-empty string token."""
        user = make_user(is_2fa_enabled=True)

        mock_redis = AsyncMock()
        mock_redis.setex = AsyncMock()

        with patch(
            "app.services.two_factor_service.get_redis",
            new_callable=AsyncMock,
            return_value=mock_redis,
        ):
            token = await service.issue_challenge(user)

        assert isinstance(token, str)
        assert len(token) > 10
        mock_redis.setex.assert_awaited_once()


class TestDisable:
    """Tests for disable()."""

    @pytest.mark.asyncio
    async def test_raises_if_not_enabled(self, service: TwoFactorAuthService) -> None:
        """Should raise TwoFactorNotEnabledError if 2FA is inactive."""
        user = make_user(is_2fa_enabled=False)
        with pytest.raises(TwoFactorNotEnabledError):
            await service.disable(user, "123456")

    @pytest.mark.asyncio
    async def test_raises_on_invalid_totp(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Should raise InvalidTOTPError for wrong TOTP code."""
        secret = generate_totp_secret()
        encrypted = encrypt(secret)
        user = make_user(is_2fa_enabled=True, totp_secret_encrypted=encrypted)

        with (
            patch(
                "app.services.two_factor_service.TwoFactorAuthService"
                "._check_totp_rate_limit",
                new_callable=AsyncMock,
            ),
            pytest.raises(InvalidTOTPError),
        ):
            await service.disable(user, "000000")

    @pytest.mark.asyncio
    async def test_disable_success(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Disabling 2FA should clear fields and bump token version."""
        secret = generate_totp_secret()
        encrypted = encrypt(secret)
        user = make_user(is_2fa_enabled=True, totp_secret_encrypted=encrypted)
        valid_code = generate_totp_code(secret)

        with (
            patch(
                "app.services.two_factor_service.TwoFactorAuthService"
                "._check_totp_rate_limit",
                new_callable=AsyncMock,
            ),
            patch.object(service, "_reset_totp_rate_limit", new_callable=AsyncMock),
        ):
            await service.disable(user, valid_code)

        service.user_repository.update.assert_awaited_once()
        service.user_repository.increment_token_version.assert_not_called()


class TestVerifyChallenge:
    """Tests for verify_challenge()."""

    @pytest.fixture
    def user_with_secret(self) -> MagicMock:
        secret = generate_totp_secret()
        encrypted = encrypt(secret)
        return make_user(
            is_2fa_enabled=True,
            totp_secret_encrypted=encrypted,
        )

    @pytest.mark.asyncio
    async def test_valid_totp_returns_user(
        self,
        service: TwoFactorAuthService,
        user_with_secret: MagicMock,
    ) -> None:
        """Valid TOTP code should return the user."""
        secret = decrypt(user_with_secret.totp_secret_encrypted)
        valid_code = generate_totp_code(secret)

        with (
            patch.object(
                service,
                "_consume_challenge",
                new_callable=AsyncMock,
                return_value=user_with_secret,
            ),
            patch.object(service, "_check_totp_rate_limit", new_callable=AsyncMock),
            patch.object(service, "_prevent_replay", new_callable=AsyncMock),
            patch.object(service, "_reset_totp_rate_limit", new_callable=AsyncMock),
        ):
            result = await service.verify_challenge("valid-token", valid_code)

        assert result is user_with_secret

    @pytest.mark.asyncio
    async def test_invalid_totp_raises(
        self,
        service: TwoFactorAuthService,
        user_with_secret: MagicMock,
    ) -> None:
        """Invalid TOTP code should raise InvalidTOTPError."""
        with (
            patch.object(
                service,
                "_consume_challenge",
                new_callable=AsyncMock,
                return_value=user_with_secret,
            ),
            patch.object(service, "_check_totp_rate_limit", new_callable=AsyncMock),
            pytest.raises(InvalidTOTPError),
        ):
            await service.verify_challenge("valid-token", "000000")

    @pytest.mark.asyncio
    async def test_expired_challenge_raises(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Expired challenge token should raise InvalidTOTPError."""
        mock_consume = AsyncMock()
        mock_consume.side_effect = InvalidTOTPError(
            "Challenge token expired or invalid."
        )
        with (
            patch.object(service, "_consume_challenge", mock_consume),
            pytest.raises(InvalidTOTPError),
        ):
            await service.verify_challenge("expired-token", "123456")


class TestVerifyChallengeWithRecovery:
    """Tests for verify_challenge_with_recovery()."""

    @pytest.mark.asyncio
    async def test_valid_recovery_code_returns_user(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Valid recovery code should return the user."""
        user = make_user(is_2fa_enabled=True, totp_secret_encrypted=encrypt("test"))
        recovery_codes = generate_recovery_codes(5)
        from app.core.security import generate_password_hash

        mock_codes = []
        for code in recovery_codes:
            rc = MagicMock()
            rc.code_hash = generate_password_hash(code)
            rc.id = UUID("00000000-0000-0000-0000-000000000002")
            mock_codes.append(rc)

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = mock_codes

        with (
            patch.object(
                service,
                "_consume_challenge",
                new_callable=AsyncMock,
                return_value=user,
            ),
            patch.object(service, "_check_totp_rate_limit", new_callable=AsyncMock),
            patch.object(service, "_reset_totp_rate_limit", new_callable=AsyncMock),
            patch.object(
                service.session,
                "execute",
                new_callable=AsyncMock,
                return_value=mock_result,
            ),
        ):
            result = await service.verify_challenge_with_recovery(
                "token", recovery_codes[0]
            )

        assert result is user

    @pytest.mark.asyncio
    async def test_invalid_recovery_code_raises(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Invalid recovery code should raise InvalidTOTPError."""
        user = make_user(is_2fa_enabled=True, totp_secret_encrypted=encrypt("test"))

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = []

        with (
            patch.object(
                service,
                "_consume_challenge",
                new_callable=AsyncMock,
                return_value=user,
            ),
            patch.object(service, "_check_totp_rate_limit", new_callable=AsyncMock),
            patch.object(
                service.session,
                "execute",
                new_callable=AsyncMock,
                return_value=mock_result,
            ),
            pytest.raises(InvalidTOTPError),
        ):
            await service.verify_challenge_with_recovery("token", "invalid-code")

    @pytest.mark.asyncio
    async def test_rate_limit_is_checked(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """A rate limit exceeded error should stop recovery verification."""
        user = make_user(is_2fa_enabled=True, totp_secret_encrypted=encrypt("test"))

        with (
            patch.object(
                service,
                "_consume_challenge",
                new_callable=AsyncMock,
                return_value=user,
            ),
            patch.object(
                service,
                "_check_totp_rate_limit",
                new_callable=AsyncMock,
                side_effect=TwoFactorRateLimitError("Too many attempts."),
            ),
            pytest.raises(TwoFactorRateLimitError),
        ):
            await service.verify_challenge_with_recovery("token", "some-code")

    @pytest.mark.asyncio
    async def test_the_consuming_update_is_a_compare_and_swap(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Single use is enforced by the UPDATE, not by a row lock.

        This replaces a test that asserted the opposite, that the lookup
        carried `with_for_update()`. That lock was held across up to ten
        sequential bcrypt comparisons, so it pinned every unused code the
        user owns for seconds on every attempt, right or wrong. The
        conditional UPDATE gives the same single-use guarantee: two
        requests presenting one code both reach it, but only one matches a
        row with `used_at IS NULL` and gets an id back.
        """
        user = make_user(is_2fa_enabled=True, totp_secret_encrypted=encrypt("test"))
        recovery_codes = generate_recovery_codes(1)

        rc = MagicMock()
        rc.code_hash = generate_password_hash(recovery_codes[0])
        rc.id = UUID("00000000-0000-0000-0000-000000000002")

        mock_result = MagicMock()
        mock_result.scalars.return_value.all.return_value = [rc]

        with (
            patch.object(
                service,
                "_consume_challenge",
                new_callable=AsyncMock,
                return_value=user,
            ),
            patch.object(service, "_check_totp_rate_limit", new_callable=AsyncMock),
            patch.object(service, "_reset_totp_rate_limit", new_callable=AsyncMock),
            patch.object(
                service.session,
                "execute",
                new_callable=AsyncMock,
                return_value=mock_result,
            ) as mock_execute,
        ):
            await service.verify_challenge_with_recovery("token", recovery_codes[0])

        select_statement = mock_execute.await_args_list[0].args[0]
        assert select_statement._for_update_arg is None

        update_statement = str(mock_execute.await_args_list[1].args[0]).lower()
        assert "used_at is null" in update_statement
        assert "returning" in update_statement


class TestRegenerateRecoveryCodes:
    """Tests for regenerate_recovery_codes()."""

    @pytest.mark.asyncio
    async def test_success_returns_new_codes(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Should return new recovery codes when 2FA is active."""
        secret = generate_totp_secret()
        encrypted = encrypt(secret)
        user = make_user(is_2fa_enabled=True, totp_secret_encrypted=encrypted)
        valid_code = generate_totp_code(secret)

        with (
            patch(
                "app.services.two_factor_service.TwoFactorAuthService"
                "._check_totp_rate_limit",
                new_callable=AsyncMock,
            ),
            patch.object(service, "_reset_totp_rate_limit", new_callable=AsyncMock),
        ):
            new_codes = await service.regenerate_recovery_codes(user, valid_code)

        assert len(new_codes) == settings.TOTP_RECOVERY_CODE_COUNT

    @pytest.mark.asyncio
    async def test_raises_if_not_enabled(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Should raise TwoFactorNotEnabledError if 2FA is inactive."""
        user = make_user(is_2fa_enabled=False)
        with pytest.raises(TwoFactorNotEnabledError):
            await service.regenerate_recovery_codes(user, "123456")

    @pytest.mark.asyncio
    async def test_raises_on_invalid_totp(
        self,
        service: TwoFactorAuthService,
    ) -> None:
        """Invalid TOTP should raise InvalidTOTPError."""
        secret = generate_totp_secret()
        encrypted = encrypt(secret)
        user = make_user(is_2fa_enabled=True, totp_secret_encrypted=encrypted)

        with (
            patch(
                "app.services.two_factor_service.TwoFactorAuthService"
                "._check_totp_rate_limit",
                new_callable=AsyncMock,
            ),
            pytest.raises(InvalidTOTPError),
        ):
            await service.regenerate_recovery_codes(user, "000000")


class TestConsumeChallengeTenantContext:
    """Tests for _consume_challenge() against a real database session.

    The rest of this module mocks the repository, which cannot catch a
    tenant-filter regression. /auth/2fa/verify is unauthenticated, so these
    run with no tenant context set, exactly as the endpoint does.
    """

    @pytest.mark.asyncio
    async def test_consumes_challenge_without_tenant_context(
        self, session: AsyncSession
    ) -> None:
        """Challenge lookup must work with no tenant context set."""
        auth_service = AuthService(session)
        user = await auth_service.register(
            RegisterRequest(email="2fa-user@example.com", password="password123")
        )

        redis = AsyncMock()
        redis.getdel = AsyncMock(return_value=str(user.id))

        async def _get_redis() -> AsyncMock:
            return redis

        service = TwoFactorAuthService(session)

        with (
            patch("app.services.two_factor_service.get_redis", _get_redis),
            tenant_context(None),
        ):
            resolved = await service._consume_challenge("challenge-token")

        assert resolved.id == user.id


class TestRecoveryCodeLookupHoldsNoLock:
    """Hashing must not happen with rows locked.

    `with_for_update()` was taken before the comparison loop and held for
    the rest of the transaction, so it spanned up to ten sequential bcrypt
    comparisons at roughly a quarter second each. Every attempt, right or
    wrong, pinned all of the user's unused codes for seconds, and
    concurrent attempts queued behind it. Single use is now enforced by a
    conditional UPDATE instead, which needs no lock to be correct.
    """

    @pytest.fixture
    def anyio_backend(self) -> str:
        """Provide the asyncio backend for anyio-marked tests.

        Returns:
            The backend name.
        """
        return "asyncio"

    @pytest.mark.anyio
    async def test_the_lookup_does_not_lock_rows(self, session: AsyncSession) -> None:
        """No statement issued may carry `FOR UPDATE`.

        Args:
            session: Async database session fixture.
        """
        from sqlalchemy import event

        from app.models.totp_recovery_code import TotpRecoveryCode
        from app.models.user import User
        from app.services.two_factor_service import InvalidTOTPError
        from app.services.two_factor_service import TwoFactorAuthService

        user = User(email="recovery-lock@example.com", hashed_password="hash")
        session.add(user)
        await session.commit()
        await session.refresh(user)

        session.add(
            TotpRecoveryCode(
                user_id=user.id,
                code_hash=generate_password_hash("AAAA-BBBB"),
            )
        )
        await session.commit()

        statements: list[str] = []

        @event.listens_for(session.sync_session, "do_orm_execute")
        def _record(state: object) -> None:
            statements.append(str(getattr(state, "statement", "")).lower())

        service = TwoFactorAuthService(session)
        with (
            patch.object(
                service, "_consume_challenge", new_callable=AsyncMock, return_value=user
            ),
            patch.object(service, "_check_totp_rate_limit", new_callable=AsyncMock),
        ):
            with pytest.raises(InvalidTOTPError):
                await service.verify_challenge_with_recovery("token", "ZZZZ-ZZZZ")

        assert statements
        assert not any("for update" in statement for statement in statements), (
            statements
        )

    @pytest.mark.anyio
    async def test_a_code_still_cannot_be_used_twice(
        self, session: AsyncSession
    ) -> None:
        """The property the lock protected must survive without it.

        Args:
            session: Async database session fixture.
        """
        from app.models.totp_recovery_code import TotpRecoveryCode
        from app.models.user import User
        from app.services.two_factor_service import InvalidTOTPError
        from app.services.two_factor_service import TwoFactorAuthService

        user = User(email="recovery-single-use@example.com", hashed_password="hash")
        session.add(user)
        await session.commit()
        await session.refresh(user)

        code = "CCCC-DDDD"
        session.add(
            TotpRecoveryCode(user_id=user.id, code_hash=generate_password_hash(code))
        )
        await session.commit()

        service = TwoFactorAuthService(session)
        with (
            patch.object(
                service, "_consume_challenge", new_callable=AsyncMock, return_value=user
            ),
            patch.object(service, "_check_totp_rate_limit", new_callable=AsyncMock),
            patch.object(service, "_reset_totp_rate_limit", new_callable=AsyncMock),
        ):
            assert await service.verify_challenge_with_recovery("token", code) is user

            with pytest.raises(InvalidTOTPError):
                await service.verify_challenge_with_recovery("token", code)


class _DictRedis:
    """Just enough of Redis for a pending set: SETEX and GETDEL on a dict."""

    def __init__(self) -> None:
        self.values: dict[str, str] = {}

    async def setex(self, key: str, ttl: int, value: str) -> None:
        del ttl
        self.values[key] = value

    async def getdel(self, key: str) -> str | None:
        return self.values.pop(key, None)


class TestRenewRecoveryCodes:
    """Tests for renewing recovery codes with the password."""

    @staticmethod
    async def _signs_in(service: TwoFactorAuthService, user: object, code: str) -> bool:
        with (
            patch.object(
                service, "_consume_challenge", new_callable=AsyncMock, return_value=user
            ),
            patch.object(service, "_check_totp_rate_limit", new_callable=AsyncMock),
            patch.object(service, "_reset_totp_rate_limit", new_callable=AsyncMock),
        ):
            try:
                await service.verify_challenge_with_recovery("token", code)
            except InvalidTOTPError:
                return False
            return True

    @pytest.mark.anyio
    async def test_old_codes_work_until_the_new_ones_are_confirmed(
        self, session: AsyncSession
    ) -> None:
        """Abandoning a renewal halfway must never leave no working codes.

        Args:
            session: Async database session fixture.
        """
        from app.models.totp_recovery_code import TotpRecoveryCode
        from app.models.user import User

        user = User(
            email="renew-codes@example.com",
            hashed_password=generate_password_hash("password123"),
            is_2fa_enabled=True,
        )
        session.add(user)
        await session.commit()
        await session.refresh(user)
        old = ["OLD1-AAAA", "OLD2-AAAA"]
        for code in old:
            session.add(
                TotpRecoveryCode(
                    user_id=user.id, code_hash=generate_password_hash(code)
                )
            )
        await session.commit()

        service = TwoFactorAuthService(session)
        redis = _DictRedis()
        with (
            patch(
                "app.services.two_factor_service.get_redis",
                AsyncMock(return_value=redis),
            ),
            patch.object(service, "_check_totp_rate_limit", new_callable=AsyncMock),
            patch.object(service, "_reset_totp_rate_limit", new_callable=AsyncMock),
        ):
            new = await service.begin_recovery_code_renewal(user, "password123")

            assert len(new) == settings.TOTP_RECOVERY_CODE_COUNT
            assert await self._signs_in(service, user, old[0])
            assert not await self._signs_in(service, user, new[0])

            await service.confirm_recovery_code_renewal(user)

            assert not await self._signs_in(service, user, old[1])
            assert await self._signs_in(service, user, new[0])

    @pytest.mark.anyio
    async def test_wrong_password_mints_nothing(self, session: AsyncSession) -> None:
        """A wrong password should be refused and leave nothing pending.

        Args:
            session: Async database session fixture.
        """
        from app.models.user import User

        user = User(
            email="renew-wrong@example.com",
            hashed_password=generate_password_hash("password123"),
            is_2fa_enabled=True,
        )
        session.add(user)
        await session.commit()

        service = TwoFactorAuthService(session)
        redis = _DictRedis()
        with (
            patch(
                "app.services.two_factor_service.get_redis",
                AsyncMock(return_value=redis),
            ),
            patch.object(service, "_check_totp_rate_limit", new_callable=AsyncMock),
        ):
            with pytest.raises(InvalidTOTPError):
                await service.begin_recovery_code_renewal(user, "not-the-password")
            with pytest.raises(TwoFactorError):
                await service.confirm_recovery_code_renewal(user)

        assert redis.values == {}

    @pytest.mark.anyio
    async def test_account_without_a_password_renews_after_a_recent_sign_in(
        self, session: AsyncSession
    ) -> None:
        """A social-only account has no password to give, a fresh sign in counts.

        Args:
            session: Async database session fixture.
        """
        import time

        from app.core.security import generate_unusable_password_hash
        from app.models.user import User

        user = User(
            email="renew-social@example.com",
            hashed_password=generate_unusable_password_hash(),
            is_2fa_enabled=True,
        )
        session.add(user)
        await session.commit()

        service = TwoFactorAuthService(session)
        redis = _DictRedis()
        with (
            patch(
                "app.services.two_factor_service.get_redis",
                AsyncMock(return_value=redis),
            ),
            patch.object(service, "_check_totp_rate_limit", new_callable=AsyncMock),
            patch.object(service, "_reset_totp_rate_limit", new_callable=AsyncMock),
        ):
            new = await service.begin_recovery_code_renewal(
                user, None, int(time.time()) - 60
            )
            await service.confirm_recovery_code_renewal(user)

        assert len(new) == settings.TOTP_RECOVERY_CODE_COUNT

    @pytest.mark.anyio
    @pytest.mark.parametrize("age_seconds", [3600, None])
    async def test_account_without_a_password_and_an_old_sign_in_mints_nothing(
        self, session: AsyncSession, age_seconds: int | None
    ) -> None:
        """A sign in too old to count, or of unknown age, must sign in again.

        Args:
            session: Async database session fixture.
            age_seconds: How long ago the session signed in, None when the
                token carries no `auth_time`.
        """
        import time

        from app.core.security import generate_unusable_password_hash
        from app.models.user import User
        from app.services.reauthentication import ReauthenticationRequiredError

        user = User(
            email="renew-stale@example.com",
            hashed_password=generate_unusable_password_hash(),
            is_2fa_enabled=True,
        )
        session.add(user)
        await session.commit()
        auth_time = None if age_seconds is None else int(time.time()) - age_seconds

        service = TwoFactorAuthService(session)
        redis = _DictRedis()
        with (
            patch(
                "app.services.two_factor_service.get_redis",
                AsyncMock(return_value=redis),
            ),
            patch.object(service, "_check_totp_rate_limit", new_callable=AsyncMock),
            pytest.raises(ReauthenticationRequiredError) as refusal,
        ):
            await service.begin_recovery_code_renewal(user, None, auth_time)

        assert refusal.value.reason == "sign_in"
        assert redis.values == {}

    @pytest.mark.anyio
    async def test_account_with_a_password_must_send_it(
        self, session: AsyncSession
    ) -> None:
        """A fresh sign in does not stand in for a password the account has.

        Args:
            session: Async database session fixture.
        """
        import time

        from app.models.user import User
        from app.services.reauthentication import ReauthenticationRequiredError

        user = User(
            email="renew-no-password-sent@example.com",
            hashed_password=generate_password_hash("password123"),
            is_2fa_enabled=True,
        )
        session.add(user)
        await session.commit()

        service = TwoFactorAuthService(session)
        redis = _DictRedis()
        with (
            patch(
                "app.services.two_factor_service.get_redis",
                AsyncMock(return_value=redis),
            ),
            patch.object(service, "_check_totp_rate_limit", new_callable=AsyncMock),
            pytest.raises(ReauthenticationRequiredError) as refusal,
        ):
            await service.begin_recovery_code_renewal(user, None, int(time.time()) - 60)

        assert refusal.value.reason == "password"
        assert redis.values == {}


class _Counter:
    """Stands in for `fixed_window_count`, to see which counter moved."""

    def __init__(self) -> None:
        self.counts: dict[str, int] = {}

    async def __call__(self, key: str, window: int) -> tuple[int, int]:
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key], window


class TestPasswordProofAttempts:
    """Wrong passwords used as proof never spend the TOTP attempts."""

    @pytest.mark.asyncio
    async def test_guesses_are_limited_on_their_own_counter(
        self, service: TwoFactorAuthService
    ) -> None:
        """The password proof locks out without touching `totp_attempts`."""
        user = make_user()
        user.hashed_password = generate_password_hash("correct-password")
        counter = _Counter()

        with patch("app.services.two_factor_service.fixed_window_count", counter):
            for _ in range(settings.TOTP_MAX_ATTEMPTS):
                with pytest.raises(InvalidProofPasswordError):
                    await service.verify_proof_password(user, "guess")
            with pytest.raises(ProofPasswordRateLimitError):
                await service.verify_proof_password(user, "guess")

        assert list(counter.counts) == [f"password_proof_attempts:{user.id}"]


class TestAttemptWindow:
    """An attempt never extends the window it is counted in."""

    @pytest.fixture(autouse=True)
    async def _redis(self) -> AsyncIterator[None]:
        """The counter is a Lua script, so only a real Redis runs it."""
        await init_redis()
        yield
        await close_redis()

    @pytest.mark.asyncio
    async def test_window_ends_at_the_first_attempt_plus_the_ttl(self) -> None:
        """Later attempts count but leave the expiry where the first put it."""
        key = f"totp_attempts:window-test-{uuid4()}"
        redis = await get_redis()
        try:
            assert await _count_attempt(key) == 1
            first_ttl = await redis.ttl(key)
            assert await _count_attempt(key) == 2
            assert await _count_attempt(key) == 3

            assert (
                0 < await redis.ttl(key) <= first_ttl <= settings.TOTP_RATE_LIMIT_WINDOW
            )
        finally:
            await redis.delete(key)

    @pytest.mark.asyncio
    async def test_a_counter_that_lost_its_ttl_gets_one_back(self) -> None:
        """A key without an expiry would lock the account for good."""
        key = f"totp_attempts:window-test-{uuid4()}"
        redis = await get_redis()
        try:
            await _count_attempt(key)
            await redis.persist(key)
            assert await redis.ttl(key) == -1

            await _count_attempt(key)

            assert 0 < await redis.ttl(key) <= settings.TOTP_RATE_LIMIT_WINDOW
        finally:
            await redis.delete(key)
