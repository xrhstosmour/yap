"""Unit tests for `UserService`."""

from __future__ import annotations

import sys
from collections.abc import Generator
from datetime import UTC
from datetime import datetime
from typing import cast
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import call
from unittest.mock import patch
from uuid import uuid4
from uuid import uuid7

import pytest
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import SYSTEM_TENANT_ID
from app.core.encryption import crypto
from app.core.security import TokenRateLimitError
from app.core.security import generate_unusable_password_hash
from app.core.tenant import system_context
from app.models.audit_log import AuditAction
from app.models.audit_log import AuditLog
from app.models.file import File
from app.models.oauth_account import OAuthAccount
from app.models.user import User
from app.models.user import UserRole
from app.repositories.audit_repository import AuditLogRepository
from app.schemas.user import UserCreate
from app.schemas.user import UserUpdate
from app.schemas.user import UserUpdateMe
from app.services.user_service import UserService
from app.services.user_service import UserServiceError


def _user_service(session: AsyncSession) -> UserService:
    return UserService(cast(AsyncSession, session))


@pytest.fixture(name="mails")
def mails_fixture(monkeypatch: pytest.MonkeyPatch) -> Generator[MagicMock]:
    """Record the mail an email change sends, the link as `link`.

    The notice to the current address goes through the mail queue, which is
    stood in for and recorded as `notice`, so no test reaches a broker.
    """
    mails = MagicMock()
    notice = MagicMock()
    monkeypatch.setitem(
        sys.modules, "app.tasks.email", MagicMock(send_template_email_task=notice)
    )
    with patch(
        "app.services.user_service.AuthService.send_verification_email",
        new_callable=AsyncMock,
    ) as link:
        mails.attach_mock(link, "link")
        mails.attach_mock(notice, "notice")
        yield mails


class TestUserServiceCreate:
    """Tests for UserService create operations."""

    @pytest.mark.asyncio
    async def test_create_user(self, session: AsyncSession) -> None:
        """User should be created successfully."""
        user_create = UserCreate(
            email="test@example.com",
            password="password123",
            full_name="Test User",
        )

        user_service = _user_service(session)
        user = await user_service.create(user_create)

        assert user.email == "test@example.com"
        assert user.full_name == "Test User"
        assert user.id is not None

    @pytest.mark.asyncio
    async def test_create_user_hashes_password(self, session: AsyncSession) -> None:
        """User password should be hashed on creation."""
        user_create = UserCreate(
            email="test@example.com",
            password="password123",
        )

        user_service = _user_service(session)
        user = await user_service.create(user_create)

        assert user.hashed_password != "password123"

    @pytest.mark.asyncio
    async def test_create_user_succeeds_when_audit_log_write_fails(
        self, session: AsyncSession
    ) -> None:
        """User creation should succeed even if the audit-log write fails."""
        user_create = UserCreate(
            email="test@example.com",
            password="password123",
        )

        user_service = _user_service(session)
        user_service.audit_repository.log_user_action = AsyncMock(
            side_effect=Exception("db unavailable")
        )

        user = await user_service.create(user_create)

        assert user.email == "test@example.com"


class TestUserServiceGet:
    """Tests for UserService get operations."""

    @pytest.mark.asyncio
    async def test_get_by_id(self, session: AsyncSession) -> None:
        """User should be retrieved by ID."""
        user_create = UserCreate(
            email="test@example.com",
            password="password123",
        )

        user_service = _user_service(session)
        with system_context():
            created = await user_service.create(user_create)
            retrieved = await user_service.get_by_id(created.id)

        assert retrieved is not None
        assert retrieved.id == created.id

    @pytest.mark.asyncio
    async def test_get_by_id_not_found(self, session: AsyncSession) -> None:
        """Non-existent ID should return None."""
        user_service = _user_service(session)
        with system_context():
            retrieved = await user_service.get_by_id(uuid7())

        assert retrieved is None

    @pytest.mark.asyncio
    async def test_get_by_email(self, session: AsyncSession) -> None:
        """User should be retrieved by email."""
        user_create = UserCreate(
            email="test@example.com",
            password="password123",
        )

        user_service = _user_service(session)
        created = await user_service.create(user_create)
        retrieved = await user_service.get_by_email("test@example.com")

        assert retrieved is not None
        assert retrieved.email == created.email

    @pytest.mark.asyncio
    async def test_get_by_email_not_found(self, session: AsyncSession) -> None:
        """Non-existent email should return None."""
        user_service = _user_service(session)
        retrieved = await user_service.get_by_email("nonexistent@example.com")

        assert retrieved is None


class TestUserServiceUpdate:
    """Tests for UserService update operations."""

    @pytest.mark.asyncio
    async def test_update_user(self, session: AsyncSession) -> None:
        """User should be updated successfully."""
        user_create = UserCreate(
            email="test@example.com",
            password="password123",
        )

        user_service = _user_service(session)
        with system_context():
            created = await user_service.create(user_create)

            update_data = UserUpdate(full_name="Updated Name")
            updated = await user_service.update(
                created.id, update_data, updated_by=uuid7()
            )

        assert updated is not None
        assert updated.full_name == "Updated Name"

    @pytest.mark.asyncio
    async def test_update_email_redacts_audit_log_changes(
        self, session: AsyncSession, mails: MagicMock
    ) -> None:
        """An admin email update must not leak the new address into the audit log.

        `AuditLog.changes` is a plain, unencrypted JSON column, unlike
        `AuditLog.actor_email`, so the new email value is redacted before
        being logged.
        """
        user_create = UserCreate(
            email="original@example.com",
            password="password123",
        )

        user_service = _user_service(session)
        with system_context():
            created = await user_service.create(user_create)

            update_data = UserUpdate(email="new@example.com")
            await user_service.update(created.id, update_data, updated_by=uuid7())

            result = await session.exec(
                select(AuditLog).where(
                    AuditLog.action == AuditAction.USER_UPDATE,
                    AuditLog.resource_id == str(created.id),
                )
            )
            entry = result.one()

        assert "new@example.com" not in str(entry.changes)
        assert entry.changes is not None
        assert entry.changes["pending_email"] == "[REDACTED]"

    @pytest.mark.asyncio
    async def test_admin_email_change_waits_for_the_new_address(
        self, session: AsyncSession, mails: MagicMock
    ) -> None:
        """The account keeps its proven address until the new one's link is opened."""
        user_service = _user_service(session)
        with system_context():
            created = await user_service.create(
                UserCreate(email="before@example.com", password="password123")
            )
            created.is_verified = True
            await session.flush()

            with patch(
                "app.services.user_service.purge_user_tokens", AsyncMock()
            ) as purge:
                updated = await user_service.update(
                    created.id, UserUpdate(email="after@example.com"), uuid7()
                )

        assert updated is not None
        assert updated.email == "before@example.com"
        assert updated.pending_email == "after@example.com"
        assert updated.is_verified is True
        # Links mailed to the current address stay good, it is still the account's.
        purge.assert_not_awaited()
        mails.link.assert_awaited_once_with(updated)

    @pytest.mark.asyncio
    async def test_changing_only_the_case_of_the_own_address_applies_at_once(
        self, session: AsyncSession, mails: MagicMock
    ) -> None:
        """The address found is the user's own, so there is nothing new to prove."""
        user_service = _user_service(session)
        with system_context():
            created = await user_service.create(
                UserCreate(email="casey@example.com", password="password123")
            )
            created.is_verified = True
            await session.flush()

            updated = await user_service.update(
                created.id, UserUpdate(email="Casey@example.com"), uuid7()
            )

        assert updated is not None
        assert updated.email == "Casey@example.com"
        assert updated.pending_email is None
        assert updated.is_verified is True
        assert mails.mock_calls == []

    @pytest.mark.asyncio
    async def test_admin_update_without_email_change_keeps_verification(
        self, session: AsyncSession
    ) -> None:
        """Renaming a user must not reset a proven address."""
        user_service = _user_service(session)
        with system_context():
            created = await user_service.create(
                UserCreate(email="kept@example.com", password="password123")
            )
            created.is_verified = True
            await session.flush()

            with patch(
                "app.services.user_service.AuthService.send_verification_email",
                new_callable=AsyncMock,
            ) as send:
                updated = await user_service.update(
                    created.id,
                    UserUpdate(email="kept@example.com", full_name="Renamed"),
                    uuid7(),
                )

        assert updated is not None
        assert updated.is_verified is True
        send.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_update_user_not_found(self, session: AsyncSession) -> None:
        """Updating non-existent user should raise error."""
        user_service = _user_service(session)
        update_data = UserUpdate(full_name="Updated Name")

        with system_context():
            updated = await user_service.update(
                uuid7(), update_data, updated_by=uuid7()
            )

        assert updated is None


class TestUserServiceDelete:
    """Tests for UserService delete operations."""

    @pytest.mark.asyncio
    async def test_delete_user(self, session: AsyncSession) -> None:
        """User should be soft deleted."""
        user_create = UserCreate(
            email="test@example.com",
            password="password123",
        )

        user_service = _user_service(session)
        with system_context():
            created = await user_service.create(user_create)

            await user_service.delete(created.id, deleted_by=uuid7())

            # Should not be found after deletion.
            retrieved = await user_service.get_by_id(created.id)

        assert retrieved is None


class TestDeleteMeErasure:
    """What a self-service deletion leaves behind, against the database."""

    @pytest.mark.asyncio
    async def test_delete_me_removes_files_handle_and_audit_email(
        self, session: AsyncSession
    ) -> None:
        """The account's files, handle and email in the trail should go."""
        user_service = _user_service(session)
        with system_context():
            user = await user_service.create(
                UserCreate(email="leaving@example.com", password="password123")
            )
            user.username = "Leaving"
            user.username_normalized = "leaving"
            photo = File(
                filename="photo.png",
                mimetype="image/png",
                size=4,
                content_hash=uuid4().hex,
                bucket="uploads",
                object_key=f"photos/{uuid4()}",
                thumbnail_object_key=f"thumbnails/{uuid4()}",
                uploaded_by=user.id,
                tenant_id=user.tenant_id or SYSTEM_TENANT_ID,
            )
            session.add(photo)
            await session.flush()
            await AuditLogRepository(session).log_user_action_safe(
                action=AuditAction.LOGIN,
                user_id=user.id,
                tenant_id=user.tenant_id or SYSTEM_TENANT_ID,
                email="leaving@example.com",
            )

            removed = AsyncMock()
            with patch("app.services.user_service.delete_object", removed):
                await user_service.delete_me(user)

            await session.refresh(user)
            await session.refresh(photo)
            trail = (
                await session.exec(
                    select(AuditLog).where(AuditLog.actor_id == str(user.id))
                )
            ).all()

        assert user.username is None
        assert user.username_normalized is None
        assert user.erased_username_hash == crypto.hash_for_search("leaving")
        assert photo.deleted_at is not None
        assert {call.kwargs["object_key"] for call in removed.await_args_list} == {
            photo.object_key,
            photo.thumbnail_object_key,
        }
        assert trail
        assert all(entry.actor_email is None for entry in trail)

    @pytest.mark.asyncio
    async def test_delete_me_survives_storage_being_down(
        self, session: AsyncSession
    ) -> None:
        """A storage failure should leave an object behind, not the account."""
        user_service = _user_service(session)
        with system_context():
            user = await user_service.create(
                UserCreate(email="stuck@example.com", password="password123")
            )
            session.add(
                File(
                    filename="photo.png",
                    mimetype="image/png",
                    size=4,
                    content_hash=uuid4().hex,
                    bucket="uploads",
                    object_key=f"photos/{uuid4()}",
                    uploaded_by=user.id,
                    tenant_id=user.tenant_id or SYSTEM_TENANT_ID,
                )
            )
            await session.flush()

            with patch(
                "app.services.user_service.delete_object",
                AsyncMock(side_effect=ConnectionError("storage is down")),
            ):
                await user_service.delete_me(user)

            await session.refresh(user)

        assert user.deleted_at is not None

    @staticmethod
    async def _linked(user_service: UserService, email: str) -> User:
        """An account linked to Apple, with a refresh token, and to Google."""
        user = await user_service.create(
            UserCreate(email=email, password="password123")
        )
        tenant_id = user.tenant_id or SYSTEM_TENANT_ID
        user_service.session.add_all(
            [
                OAuthAccount(
                    user_id=user.id,
                    provider="apple",
                    provider_user_id=f"apple-{user.id}",
                    refresh_token="apple-refresh",
                    refresh_token_client_id="com.example.app",
                    tenant_id=tenant_id,
                ),
                OAuthAccount(
                    user_id=user.id,
                    provider="google",
                    provider_user_id=f"google-{user.id}",
                    tenant_id=tenant_id,
                ),
            ]
        )
        await user_service.session.flush()
        return user

    @pytest.mark.asyncio
    async def test_delete_me_unlinks_providers_and_revokes_apple(
        self, session: AsyncSession
    ) -> None:
        user_service = _user_service(session)
        with system_context():
            user = await self._linked(user_service, "apple-leaving@example.com")

            revoke = AsyncMock()
            with patch("app.services.user_service.revoke_apple_token", revoke):
                await user_service.delete_me(user)

            links = (
                await session.exec(
                    select(OAuthAccount).where(OAuthAccount.user_id == user.id)
                )
            ).all()

        revoke.assert_awaited_once_with("apple-refresh", "com.example.app")
        assert links == []

    @pytest.mark.asyncio
    async def test_delete_me_survives_apple_being_down(
        self, session: AsyncSession
    ) -> None:
        user_service = _user_service(session)
        with system_context():
            user = await self._linked(user_service, "apple-stuck@example.com")

            with patch(
                "app.services.user_service.revoke_apple_token",
                AsyncMock(side_effect=ConnectionError("Apple is down")),
            ):
                await user_service.delete_me(user)

            await session.refresh(user)

        assert user.deleted_at is not None


# ============================================================================ #
# Mock-based unit tests
# ============================================================================ #


@pytest.fixture
def mock_session() -> MagicMock:
    """Build a MagicMock simulating an AsyncSession."""
    session = MagicMock()
    nested = MagicMock()
    nested.__aenter__ = AsyncMock()
    # False, or the savepoint swallows whatever the code under test raises.
    nested.__aexit__ = AsyncMock(return_value=False)
    session.begin_nested.return_value = nested
    return session


@pytest.fixture
def mock_user_service(mock_session: MagicMock) -> UserService:
    """Build a UserService with mocked repositories."""
    svc = UserService(mock_session)
    svc.user_repository = MagicMock()
    svc.audit_repository = MagicMock()
    svc.personal_data = MagicMock()
    svc.personal_data.collect = AsyncMock(return_value={"account": {}, "records": {}})
    return svc


def _make_user_mock(**overrides: object) -> MagicMock:
    """Build a MagicMock with common User attributes."""
    user = MagicMock(spec=User)
    user.id = uuid4()
    user.email = "test@example.com"
    user.full_name = "Test User"
    user.phone = None
    user.hashed_password = "$2b$12$hashedsecretvalueherehashedsecr"
    user.is_active = True
    user.is_verified = False
    user.pending_email = None
    user.username_normalized = None
    user.erased_username_hash = None
    user.token_version = 1
    user.tenant_id = uuid4()
    user.created_at = datetime.now(UTC)
    user.updated_at = datetime.now(UTC)
    for key, value in overrides.items():
        setattr(user, key, value)
    return user


# update_me / update_profile


class TestUpdateProfile:
    """Tests for UserService.update_profile() (update_me)."""

    @pytest.mark.asyncio
    async def test_update_full_name(self, mock_user_service: UserService) -> None:
        """Should update the user's full_name field."""
        user = _make_user_mock(full_name="Old Name")
        updated = _make_user_mock(full_name="New Name", id=user.id)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.user_repository.get = AsyncMock(return_value=updated)

        data = UserUpdateMe.model_construct(full_name="New Name")
        result = await mock_user_service.update_profile(user, data)

        assert result.full_name == "New Name"
        mock_user_service.user_repository.update.assert_awaited_once_with(
            user.id, {"full_name": "New Name"}
        )
        mock_user_service.user_repository.get.assert_awaited_once_with(user.id)

    @pytest.mark.asyncio
    async def test_update_email_waits_for_the_new_address(
        self, mock_user_service: UserService, mails: MagicMock
    ) -> None:
        """The account keeps its address until the new one's link is opened."""
        user = _make_user_mock(email="old@example.com")
        updated = _make_user_mock(
            email="old@example.com", pending_email="new@example.com", id=user.id
        )
        mock_user_service.user_repository.get_by_email = AsyncMock(return_value=None)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.user_repository.get = AsyncMock(return_value=updated)

        data = UserUpdateMe.model_construct(
            email="new@example.com", current_password="correct-password"
        )
        with (
            patch("app.services.user_service.verify_password", return_value=True),
            patch("app.services.user_service.purge_user_tokens", AsyncMock()) as purge,
        ):
            await mock_user_service.update_profile(user, data)

        mock_user_service.user_repository.update.assert_awaited_once_with(
            user.id, {"pending_email": "new@example.com"}
        )
        # Links mailed to the current address stay good, it is still the account's.
        purge.assert_not_awaited()
        mails.link.assert_awaited_once_with(updated)

    @pytest.mark.asyncio
    async def test_changing_only_the_case_applies_at_once(
        self, mock_user_service: UserService, mails: MagicMock
    ) -> None:
        """The account's own address in another case has nothing new to prove."""
        user = _make_user_mock(email="casey@example.com", is_verified=True)
        mock_user_service.user_repository.get_by_email = AsyncMock(return_value=user)
        mock_user_service.user_repository.update = AsyncMock(return_value=user)
        mock_user_service.user_repository.get = AsyncMock(return_value=user)

        data = UserUpdateMe.model_construct(
            email="Casey@example.com", current_password="correct-password"
        )
        with patch("app.services.user_service.verify_password", return_value=True):
            await mock_user_service.update_profile(user, data)

        mock_user_service.user_repository.update.assert_awaited_once_with(
            user.id, {"email": "Casey@example.com"}
        )
        assert mails.mock_calls == []

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("current_password", "password_matches", "message"),
        [
            (None, True, "Current password is required"),
            ("wrong-password", False, "Current password is incorrect"),
        ],
    )
    async def test_update_email_needs_the_current_password(
        self,
        mock_user_service: UserService,
        current_password: str | None,
        password_matches: bool,
        message: str,
    ) -> None:
        """A stolen session must not be able to repoint the account's email.

        The new address would receive the password reset, so the change
        stays behind the password and nothing is written without it.
        """
        user = _make_user_mock(email="old@example.com")
        mock_user_service.user_repository.get_by_email = AsyncMock(return_value=None)
        mock_user_service.user_repository.update = AsyncMock()

        data = UserUpdateMe.model_construct(
            email="new@example.com", current_password=current_password
        )
        with patch(
            "app.services.user_service.verify_password", return_value=password_matches
        ):
            with pytest.raises(UserServiceError, match=message):
                await mock_user_service.update_profile(user, data)

        mock_user_service.user_repository.update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_account_without_a_password_changes_its_email_without_one(
        self, mock_user_service: UserService, mails: MagicMock
    ) -> None:
        """A Google or Apple account has no password to give for its email change."""
        user = _make_user_mock(
            email="old@example.com", hashed_password=generate_unusable_password_hash()
        )
        updated = _make_user_mock(
            email="old@example.com", pending_email="new@example.com", id=user.id
        )
        mock_user_service.user_repository.get_by_email = AsyncMock(return_value=None)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.user_repository.get = AsyncMock(return_value=updated)

        data = UserUpdateMe.model_construct(email="new@example.com")
        await mock_user_service.update_profile(user, data)

        mock_user_service.user_repository.update.assert_awaited_once_with(
            user.id, {"pending_email": "new@example.com"}
        )
        mails.link.assert_awaited_once_with(updated)

    @pytest.mark.asyncio
    async def test_an_account_without_a_password_still_needs_one_for_a_new_password(
        self, mock_user_service: UserService
    ) -> None:
        """Only the email change skips the password, setting one still asks for it."""
        user = _make_user_mock(hashed_password=generate_unusable_password_hash())
        mock_user_service.user_repository.update = AsyncMock()

        data = UserUpdateMe.model_construct(new_password="new-password-1")
        with pytest.raises(UserServiceError, match="Current password is required"):
            await mock_user_service.update_profile(user, data)

        mock_user_service.user_repository.update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_update_email_survives_the_verification_cooldown(
        self, mock_user_service: UserService, mails: MagicMock
    ) -> None:
        """A throttled link must not fail the email change or hold back the notice."""
        user = _make_user_mock(email="old@example.com")
        updated = _make_user_mock(
            email="old@example.com", pending_email="new@example.com", id=user.id
        )
        mock_user_service.user_repository.get_by_email = AsyncMock(return_value=None)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.user_repository.get = AsyncMock(return_value=updated)
        mails.link.side_effect = TokenRateLimitError("wait")

        data = UserUpdateMe.model_construct(
            email="new@example.com", current_password="correct-password"
        )
        with patch("app.services.user_service.verify_password", return_value=True):
            result = await mock_user_service.update_profile(user, data)

        assert result is updated
        mails.notice.delay.assert_called_once()

    @pytest.mark.asyncio
    async def test_new_password_revokes_mailed_links(
        self, mock_user_service: UserService
    ) -> None:
        """A reset link mailed before a password change must die with it."""
        user = _make_user_mock()
        mock_user_service.user_repository.update = AsyncMock(return_value=user)
        mock_user_service.user_repository.get = AsyncMock(return_value=user)

        data = UserUpdateMe.model_construct(
            new_password="new-password-1", current_password="correct-password"
        )
        with (
            patch("app.services.user_service.verify_password", return_value=True),
            patch("app.services.user_service.purge_user_tokens", AsyncMock()) as purge,
        ):
            await mock_user_service.update_profile(user, data)

        purge.assert_awaited_once_with(user.id)

    @pytest.mark.asyncio
    async def test_new_password_cancels_a_waiting_email_change(
        self, mock_user_service: UserService
    ) -> None:
        """A new password is how the owner takes back an account somebody moved."""
        user = _make_user_mock(pending_email="new@example.com")
        mock_user_service.user_repository.update = AsyncMock(return_value=user)
        mock_user_service.user_repository.get = AsyncMock(return_value=user)

        data = UserUpdateMe.model_construct(
            new_password="new-password-1", current_password="correct-password"
        )
        with patch("app.services.user_service.verify_password", return_value=True):
            await mock_user_service.update_profile(user, data)

        update_data = mock_user_service.user_repository.update.await_args.args[1]
        assert update_data["pending_email"] is None

    @pytest.mark.asyncio
    async def test_email_and_password_together_mail_the_link_after_the_purge(
        self, mock_user_service: UserService, mails: MagicMock
    ) -> None:
        """The purge revokes verification links, so the new one has to follow it."""
        user = _make_user_mock(email="old@example.com")
        updated = _make_user_mock(
            email="old@example.com", pending_email="new@example.com", id=user.id
        )
        mock_user_service.user_repository.get_by_email = AsyncMock(return_value=None)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.user_repository.get = AsyncMock(return_value=updated)

        data = UserUpdateMe.model_construct(
            email="new@example.com",
            new_password="new-password-1",
            current_password="correct-password",
        )
        with (
            patch("app.services.user_service.verify_password", return_value=True),
            patch("app.services.user_service.purge_user_tokens", AsyncMock()) as purge,
        ):
            mails.attach_mock(purge, "purge")
            await mock_user_service.update_profile(user, data)

        purged = mails.mock_calls.index(call.purge(user.id))
        assert purged < mails.mock_calls.index(call.link(updated))

    @pytest.mark.asyncio
    async def test_update_both_fields(
        self, mock_user_service: UserService, mails: MagicMock
    ) -> None:
        """Should update full_name at once and leave the email waiting."""
        user = _make_user_mock(full_name="Old", email="old@example.com")
        updated = _make_user_mock(
            full_name="New",
            email="old@example.com",
            pending_email="new@example.com",
            id=user.id,
        )
        mock_user_service.user_repository.get_by_email = AsyncMock(return_value=None)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.user_repository.get = AsyncMock(return_value=updated)

        data = UserUpdateMe.model_construct(
            full_name="New",
            email="new@example.com",
            current_password="correct-password",
        )
        with patch("app.services.user_service.verify_password", return_value=True):
            await mock_user_service.update_profile(user, data)

        mock_user_service.user_repository.update.assert_awaited_once_with(
            user.id,
            {"pending_email": "new@example.com", "full_name": "New"},
        )

    @pytest.mark.asyncio
    async def test_no_changes_refreshes_and_returns_user(
        self, mock_user_service: UserService
    ) -> None:
        """Should refresh from DB and return user when no fields are set."""
        user = _make_user_mock()
        mock_user_service.user_repository.get = AsyncMock(return_value=user)

        data = UserUpdateMe.model_construct()  # no fields set
        result = await mock_user_service.update_profile(user, data)

        assert result is user
        mock_user_service.user_repository.update.assert_not_called()
        mock_user_service.user_repository.get.assert_awaited_once_with(user.id)

    @pytest.mark.asyncio
    async def test_update_phone(self, mock_user_service: UserService) -> None:
        """Should update the user's phone number."""
        user = _make_user_mock(phone=None)
        updated = _make_user_mock(phone="+306912345678", id=user.id)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.user_repository.get = AsyncMock(return_value=updated)

        data = UserUpdateMe.model_construct(phone="+306912345678")
        result = await mock_user_service.update_profile(user, data)

        assert result.phone == "+306912345678"
        mock_user_service.user_repository.update.assert_awaited_once_with(
            user.id, {"phone": "+306912345678"}
        )

    @pytest.mark.asyncio
    async def test_update_phone_clears_phone(
        self, mock_user_service: UserService
    ) -> None:
        """Should clear the phone field when phone is explicitly set to None."""
        user = _make_user_mock(phone="+306912345678")
        updated = _make_user_mock(phone=None, id=user.id)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.user_repository.get = AsyncMock(return_value=updated)

        data = UserUpdateMe.model_construct(phone=None)
        result = await mock_user_service.update_profile(user, data)

        assert result.phone is None
        # phone=None in model_fields_set means the user wants to clear it.
        mock_user_service.user_repository.update.assert_awaited_once_with(
            user.id, {"phone": None}
        )

    @pytest.mark.asyncio
    async def test_update_phone_called(self, mock_user_service: UserService) -> None:
        """Phone field triggers update."""
        user = _make_user_mock(phone=None)
        updated = _make_user_mock(phone="+12025551234", id=user.id)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.user_repository.get = AsyncMock(return_value=updated)

        data = UserUpdateMe.model_construct(phone="+12025551234")
        result = await mock_user_service.update_profile(user, data)

        assert result.phone == "+12025551234"
        mock_user_service.user_repository.update.assert_awaited_once_with(
            user.id, {"phone": "+12025551234"}
        )

    @pytest.mark.asyncio
    async def test_update_password_bumps_token_version_atomically(
        self, mock_user_service: UserService
    ) -> None:
        """token_version must be a SQL expression, not a stale Python read.

        `User.token_version + 1` (the class attribute) compiles to
        `SET token_version = token_version + 1`, atomic against a concurrent
        bump. `user.token_version + 1` (the loaded instance's value) would
        instead write a fixed number computed from a value that could already
        be stale by the time this UPDATE runs, silently losing a concurrent
        increment.
        """
        user = _make_user_mock(hashed_password="$2b$12$oldhash", token_version=5)
        updated = _make_user_mock(id=user.id, token_version=6)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.user_repository.get = AsyncMock(return_value=updated)

        data = UserUpdateMe.model_construct(
            new_password="new-strong-password",
            current_password="correct-password",
        )
        with patch("app.services.user_service.verify_password", return_value=True):
            await mock_user_service.update_profile(user, data)

        mock_user_service.user_repository.update.assert_awaited_once()
        call_data = mock_user_service.user_repository.update.await_args.args[1]
        assert str(call_data["token_version"]) == str(User.token_version + 1)

    @pytest.mark.asyncio
    async def test_an_email_change_tells_the_current_address(
        self, mock_user_service: UserService, mails: MagicMock
    ) -> None:
        """The address being left hears of the change, with the new one masked."""
        user = _make_user_mock(email="old@example.com")
        updated = _make_user_mock(
            email="old@example.com", pending_email="new@example.org", id=user.id
        )
        mock_user_service.user_repository.get_by_email = AsyncMock(return_value=None)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.user_repository.get = AsyncMock(return_value=updated)

        data = UserUpdateMe.model_construct(
            email="new@example.org", current_password="correct-password"
        )
        with patch("app.services.user_service.verify_password", return_value=True):
            await mock_user_service.update_profile(user, data)

        mails.notice.delay.assert_called_once()
        sent = mails.notice.delay.call_args.kwargs
        assert sent["to_email"] == "old@example.com"
        assert sent["template_name"] == "email_change_notice.html"
        assert sent["context"]["masked_email"] == "***@example.org"
        assert sent["context"]["by_administrator"] is False
        assert "new@example.org" not in str(sent)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "changes",
        [{"email": "test@example.com"}, {"full_name": "New Name"}],
        ids=["same address", "name only"],
    )
    async def test_no_notice_without_an_email_change(
        self,
        mock_user_service: UserService,
        mails: MagicMock,
        changes: dict[str, str],
    ) -> None:
        """Saving the profile without a new address mails nobody."""
        user = _make_user_mock()
        mock_user_service.user_repository.update = AsyncMock(return_value=user)
        mock_user_service.user_repository.get = AsyncMock(return_value=user)

        await mock_user_service.update_profile(
            user, UserUpdateMe.model_construct(**changes)
        )

        assert mails.mock_calls == []

    @pytest.mark.asyncio
    async def test_no_notice_for_a_refused_email_change(
        self, mock_user_service: UserService, mails: MagicMock
    ) -> None:
        """A change refused for a wrong password tells the current address nothing."""
        user = _make_user_mock()
        mock_user_service.user_repository.update = AsyncMock()

        data = UserUpdateMe.model_construct(
            email="new@example.org", current_password="wrong-password"
        )
        with (
            patch("app.services.user_service.verify_password", return_value=False),
            pytest.raises(UserServiceError, match="incorrect"),
        ):
            await mock_user_service.update_profile(user, data)

        assert mails.mock_calls == []
        mock_user_service.user_repository.update.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_an_email_change_survives_a_mail_queue_outage(
        self, mock_user_service: UserService, mails: MagicMock
    ) -> None:
        """A refused notice is logged, and the new address still gets its link."""
        user = _make_user_mock(email="old@example.com")
        updated = _make_user_mock(
            email="old@example.com", pending_email="new@example.org", id=user.id
        )
        mock_user_service.user_repository.get_by_email = AsyncMock(return_value=None)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.user_repository.get = AsyncMock(return_value=updated)
        mails.notice.delay.side_effect = ConnectionError("broker unreachable")

        data = UserUpdateMe.model_construct(
            email="new@example.org", current_password="correct-password"
        )
        with (
            patch("app.services.user_service.verify_password", return_value=True),
            patch("app.services.user_service.logger") as log,
        ):
            result = await mock_user_service.update_profile(user, data)

        assert result is updated
        mails.link.assert_awaited_once_with(updated)
        assert log.warning.call_args.args[0] == "email_task_dispatch_failed"


class TestDeleteMe:
    """Tests for UserService.delete_me(), GDPR account deletion."""

    @pytest.mark.asyncio
    async def test_delete_me_revokes_api_keys(
        self, mock_user_service: UserService, mock_session: MagicMock
    ) -> None:
        """Should revoke all active API keys via a bulk UPDATE statement."""
        user = _make_user_mock()

        mock_session.exec = AsyncMock(return_value=MagicMock())
        mock_user_service.user_repository.update = AsyncMock()
        mock_user_service.user_repository.increment_token_version = AsyncMock()
        mock_user_service.user_repository.delete = AsyncMock()
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        with patch(
            "app.services.user_service.generate_password_hash",
            return_value="$2b$12$placeholder_hash...",
        ):
            await mock_user_service.delete_me(user)

        # API key revocation, recovery-code deletion, WebAuthn-credential
        # deletion and the audit email scrub were all issued. The file lookup
        # is a SELECT and has no single target table.
        tables = {
            call.args[0].table.name
            for call in mock_session.exec.await_args_list
            if hasattr(call.args[0], "table")
        }
        assert tables == {
            "api_keys",
            "oauth_accounts",
            "totp_recovery_codes",
            "webauthn_credentials",
            "audit_logs",
        }
        mock_user_service.audit_repository.log_user_action_safe.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_delete_me_deletes_totp_recovery_codes_and_webauthn_credentials(
        self, mock_user_service: UserService, mock_session: MagicMock
    ) -> None:
        """Should hard-delete 2FA credential material, not just soft-delete it."""
        user = _make_user_mock()

        mock_session.exec = AsyncMock(return_value=MagicMock())
        mock_user_service.user_repository.update = AsyncMock()
        mock_user_service.user_repository.increment_token_version = AsyncMock()
        mock_user_service.user_repository.delete = AsyncMock()
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        with patch(
            "app.services.user_service.generate_password_hash",
            return_value="$2b$12$placeholder_hash...",
        ):
            await mock_user_service.delete_me(user)

        statements = [
            call.args[0]
            for call in mock_session.exec.await_args_list
            if hasattr(call.args[0], "table")
        ]
        recovery_code_delete = next(
            s for s in statements if s.table.name == "totp_recovery_codes"
        )
        webauthn_delete = next(
            s for s in statements if s.table.name == "webauthn_credentials"
        )
        assert recovery_code_delete.is_delete
        assert webauthn_delete.is_delete

    @pytest.mark.asyncio
    async def test_delete_me_anonymizes_personal_fields(
        self, mock_user_service: UserService, mock_session: MagicMock
    ) -> None:
        """Should replace email, phone, full_name, and hashed_password with
        GDPR-compliant placeholders, and clear 2FA state."""
        user = _make_user_mock(phone="+306912345678")

        mock_session.exec = AsyncMock(return_value=MagicMock())
        mock_user_service.user_repository.update = AsyncMock()
        mock_user_service.user_repository.increment_token_version = AsyncMock()
        mock_user_service.user_repository.delete = AsyncMock()
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        with patch(
            "app.services.user_service.generate_password_hash",
            return_value="$2b$12$placeholder_hash...",
        ):
            await mock_user_service.delete_me(user)

        expected_email = f"deleted_{user.id}@deleted.invalid"
        mock_user_service.user_repository.update.assert_awaited_once()
        call = mock_user_service.user_repository.update.await_args
        assert call is not None
        assert call.args[0] == user.id
        data = call.args[1]
        assert data["email"] == expected_email
        assert data["pending_email"] is None
        assert data["phone"] is None
        assert data["full_name"] is None
        assert data["hashed_password"] == "$2b$12$placeholder_hash..."
        assert data["is_2fa_enabled"] is False
        assert data["totp_secret_encrypted"] is None
        assert data["totp_confirmed_at"] is None
        assert data["username"] is None
        assert data["username_normalized"] is None
        assert data["erased_username_hash"] is None
        assert data["avatar_file_id"] is None
        assert "token_version" in data

    @pytest.mark.asyncio
    async def test_delete_me_invalidates_tokens_and_soft_deletes(
        self, mock_user_service: UserService, mock_session: MagicMock
    ) -> None:
        """Should invalidate tokens atomically with anonymisation and soft-delete."""
        user = _make_user_mock()

        mock_session.exec = AsyncMock(return_value=MagicMock())
        mock_user_service.user_repository.update = AsyncMock()
        mock_user_service.user_repository.increment_token_version = AsyncMock()
        mock_user_service.user_repository.delete = AsyncMock()
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        with patch(
            "app.services.user_service.generate_password_hash",
            return_value="$2b$12$placeholder...",
        ):
            await mock_user_service.delete_me(user)

        mock_user_service.user_repository.increment_token_version.assert_not_called()
        mock_user_service.user_repository.delete.assert_awaited_once_with(user.id)

    @pytest.mark.asyncio
    async def test_delete_me_logs_audit_entry(
        self, mock_user_service: UserService, mock_session: MagicMock
    ) -> None:
        """Should write an ACCOUNT_DELETION audit log entry."""
        user = _make_user_mock(tenant_id=uuid4())

        mock_session.exec = AsyncMock(return_value=MagicMock())
        mock_user_service.user_repository.update = AsyncMock()
        mock_user_service.user_repository.increment_token_version = AsyncMock()
        mock_user_service.user_repository.delete = AsyncMock()
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        with patch(
            "app.services.user_service.generate_password_hash",
            return_value="$2b$12$placeholder...",
        ):
            await mock_user_service.delete_me(user)

        mock_user_service.audit_repository.log_user_action_safe.assert_awaited_once()
        call_kwargs = (
            mock_user_service.audit_repository.log_user_action_safe.call_args.kwargs
        )
        assert call_kwargs["user_id"] == user.id
        assert call_kwargs["resource_type"] == "user"
        assert call_kwargs["resource_id"] == str(user.id)
        # The entry outlives the account, so it names it by id alone.
        assert call_kwargs["email"] is None


class TestRevokeAllSessions:
    """Tests for UserService.revoke_all_sessions()."""

    @pytest.mark.asyncio
    async def test_revoke_all_sessions_success(
        self, mock_user_service: UserService
    ) -> None:
        """Should increment token version and log audit entry."""
        target_user = _make_user_mock()
        revoked_by = _make_user_mock()

        mock_user_service.user_repository.get = AsyncMock(return_value=target_user)
        mock_user_service.user_repository.increment_token_version = AsyncMock()
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        result = await mock_user_service.revoke_all_sessions(
            user_id=target_user.id,
            revoked_by=revoked_by,
        )

        assert result is True
        mock_user_service.user_repository.increment_token_version.assert_awaited_once_with(
            target_user.id
        )
        mock_user_service.audit_repository.log_user_action_safe.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_revoke_all_sessions_user_not_found(
        self, mock_user_service: UserService
    ) -> None:
        """Should return False when target user does not exist."""
        revoked_by = _make_user_mock()
        mock_user_service.user_repository.get = AsyncMock(return_value=None)

        result = await mock_user_service.revoke_all_sessions(
            user_id=uuid4(),
            revoked_by=revoked_by,
        )

        assert result is False
        mock_user_service.user_repository.increment_token_version.assert_not_called()


# export_my_data


class TestExportMyData:
    """Tests for UserService.export_my_data(), GDPR data export."""

    @pytest.mark.asyncio
    async def test_export_returns_profile_data(
        self, mock_user_service: UserService, mock_session: MagicMock
    ) -> None:
        """Should include profile fields in the exported data."""
        from app.models.audit_log import AuditLog

        user = _make_user_mock(
            email="export@example.com",
            full_name="Export User",
            pending_email="moving@example.com",
        )

        mock_log = MagicMock(spec=AuditLog)
        mock_log.action = "login"
        mock_log.resource_type = "user"
        mock_log.resource_id = str(user.id)
        mock_log.status = "success"
        mock_log.created_at = datetime.now(UTC)
        mock_user_service.audit_repository.get_by_actor = AsyncMock(
            return_value=([], 0)
        )

        mock_api_key_repo = MagicMock()
        mock_api_key_repo.list = AsyncMock(return_value=([], 0))

        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        with patch(
            "app.repositories.api_key_repository.APIKeyRepository",
            return_value=mock_api_key_repo,
        ):
            result = await mock_user_service.export_my_data(user)

        assert result["profile"]["id"] == str(user.id)
        assert result["profile"]["email"] == "export@example.com"
        assert result["profile"]["pending_email"] == "moving@example.com"
        assert result["profile"]["full_name"] == "Export User"
        assert result["profile"]["is_active"] is True
        assert result["profile"]["is_verified"] is False

    @pytest.mark.asyncio
    async def test_export_includes_api_keys(
        self, mock_user_service: UserService, mock_session: MagicMock
    ) -> None:
        """Should include API key metadata (no secrets) in exported data."""
        user = _make_user_mock()

        mock_user_service.audit_repository.get_by_actor = AsyncMock(
            return_value=([], 0)
        )

        now = datetime.now(UTC)
        mock_api_key = MagicMock()
        mock_api_key.name = "Production Key"
        mock_api_key.description = "Used for CI/CD"
        mock_api_key.scopes = ["read", "write"]
        mock_api_key.is_active = True
        mock_api_key.created_at = now
        mock_api_key.last_used_at = now
        mock_api_key.expires_at = None

        mock_api_key_repo = MagicMock()
        mock_api_key_repo.list = AsyncMock(return_value=([mock_api_key], 1))

        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        with patch(
            "app.repositories.api_key_repository.APIKeyRepository",
            return_value=mock_api_key_repo,
        ):
            result = await mock_user_service.export_my_data(user)

        assert len(result["api_keys"]) == 1
        exported_key = result["api_keys"][0]
        assert exported_key["name"] == "Production Key"
        assert exported_key["description"] == "Used for CI/CD"
        assert exported_key["scopes"] == ["read", "write"]
        assert exported_key["is_active"] is True
        # Secrets must never be included.
        assert "key_hash" not in exported_key
        assert "key_id" not in exported_key

    @pytest.mark.asyncio
    async def test_export_includes_activity_logs(
        self, mock_user_service: UserService, mock_session: MagicMock
    ) -> None:
        """Should include recent audit activity in exported data."""
        from app.models.audit_log import AuditLog

        user = _make_user_mock()

        log1 = MagicMock(spec=AuditLog)
        log1.action = "login"
        log1.resource_type = "session"
        log1.resource_id = "sess-1"
        log1.status = "success"
        log1.created_at = datetime.now(UTC)

        log2 = MagicMock(spec=AuditLog)
        log2.action = "apikey_create"
        log2.resource_type = "api_key"
        log2.resource_id = "key-1"
        log2.status = "success"
        log2.created_at = datetime.now(UTC)

        mock_user_service.audit_repository.get_by_actor = AsyncMock(
            return_value=([log1, log2], 2)
        )

        mock_api_key_repo = MagicMock()
        mock_api_key_repo.list = AsyncMock(return_value=([], 0))

        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        with patch(
            "app.repositories.api_key_repository.APIKeyRepository",
            return_value=mock_api_key_repo,
        ):
            result = await mock_user_service.export_my_data(user)

        assert len(result["activity"]) == 2
        assert result["activity"][0]["action"] == "login"
        assert result["activity"][0]["resource_type"] == "session"
        assert result["activity"][1]["action"] == "apikey_create"

    @pytest.mark.asyncio
    async def test_export_logs_audit_entry(
        self, mock_user_service: UserService, mock_session: MagicMock
    ) -> None:
        """Should write a DATA_EXPORT audit log entry."""
        user = _make_user_mock()

        mock_user_service.audit_repository.get_by_actor = AsyncMock(
            return_value=([], 0)
        )

        mock_api_key_repo = MagicMock()
        mock_api_key_repo.list = AsyncMock(return_value=([], 0))

        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        with patch(
            "app.repositories.api_key_repository.APIKeyRepository",
            return_value=mock_api_key_repo,
        ):
            await mock_user_service.export_my_data(user)

        mock_user_service.audit_repository.log_user_action_safe.assert_awaited_once()


# list_users


class TestListUsers:
    """Tests for UserService.list_users()."""

    @pytest.mark.asyncio
    async def test_search_delegates_to_search_repository(
        self, mock_user_service: UserService
    ) -> None:
        """When a search term is provided, delegate to repository.search."""
        mock_user_service.user_repository.search = AsyncMock(return_value=([], 0))

        await mock_user_service.list_users(search="john")

        mock_user_service.user_repository.search.assert_awaited_once_with(
            "john", skip=0, limit=20, filters=None
        )
        mock_user_service.user_repository.list.assert_not_called()

    @pytest.mark.asyncio
    async def test_is_active_filter(self, mock_user_service: UserService) -> None:
        """Should pass is_active filter to repository.list."""
        mock_user_service.user_repository.list = AsyncMock(return_value=([], 0))

        await mock_user_service.list_users(is_active=True)

        mock_user_service.user_repository.list.assert_awaited_once_with(
            skip=0, limit=20, filters={"is_active": True}
        )

    @pytest.mark.asyncio
    async def test_role_filter(self, mock_user_service: UserService) -> None:
        """Should pass role filter to repository.list."""
        mock_user_service.user_repository.list = AsyncMock(return_value=([], 0))

        await mock_user_service.list_users(role=UserRole.SUPERUSER)

        mock_user_service.user_repository.list.assert_awaited_once_with(
            skip=0, limit=20, filters={"role": UserRole.SUPERUSER}
        )

    @pytest.mark.asyncio
    async def test_pagination_params(self, mock_user_service: UserService) -> None:
        """Should forward skip and limit to repository.list."""
        mock_user_service.user_repository.list = AsyncMock(return_value=([], 100))

        await mock_user_service.list_users(skip=10, limit=5)

        mock_user_service.user_repository.list.assert_awaited_once_with(
            skip=10, limit=5, filters=None
        )

    @pytest.mark.asyncio
    async def test_combined_filters(self, mock_user_service: UserService) -> None:
        """Should pass both is_active and role when both are set."""
        mock_user_service.user_repository.list = AsyncMock(return_value=([], 0))

        await mock_user_service.list_users(is_active=True, role=UserRole.USER)

        mock_user_service.user_repository.list.assert_awaited_once_with(
            skip=0, limit=20, filters={"is_active": True, "role": UserRole.USER}
        )

    @pytest.mark.asyncio
    async def test_returns_users_and_total(
        self, mock_user_service: UserService
    ) -> None:
        """Should return the user list and total count from the repository."""
        user1 = _make_user_mock(email="user1@example.com")
        user2 = _make_user_mock(email="user2@example.com")
        mock_user_service.user_repository.list = AsyncMock(
            return_value=([user1, user2], 2)
        )

        users, total = await mock_user_service.list_users()

        assert len(users) == 2
        assert total == 2
        assert users[0].email == "user1@example.com"


# update (admin fields)


class TestAdminUpdate:
    """Tests for UserService.update(), admin-specific field updates."""

    @pytest.mark.asyncio
    async def test_update_is_active_field(self, mock_user_service: UserService) -> None:
        """Admin should be able to deactivate a user via is_active=False."""
        user_id = uuid4()
        admin_id = uuid4()
        existing = _make_user_mock(id=user_id, is_active=True)
        updated = _make_user_mock(id=user_id, is_active=False)

        mock_user_service.user_repository.get = AsyncMock(return_value=existing)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        data = UserUpdate.model_construct(is_active=False)
        result = await mock_user_service.update(user_id, data, updated_by=admin_id)

        assert result.is_active is False
        mock_user_service.user_repository.update.assert_awaited_once_with(
            user_id, {"is_active": False}
        )
        mock_user_service.audit_repository.log_user_action_safe.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_update_role_field(self, mock_user_service: UserService) -> None:
        """Admin should be able to grant admin role."""
        user_id = uuid4()
        admin_id = uuid4()
        existing = _make_user_mock(id=user_id, role=UserRole.USER)
        updated = _make_user_mock(id=user_id, role=UserRole.SUPERUSER)

        mock_user_service.user_repository.get = AsyncMock(return_value=existing)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        data = UserUpdate.model_construct(role="superuser")
        result = await mock_user_service.update(user_id, data, updated_by=admin_id)

        assert result.role == UserRole.SUPERUSER
        mock_user_service.user_repository.update.assert_awaited_once_with(
            user_id, {"role": "superuser"}
        )

    @pytest.mark.asyncio
    async def test_update_multiple_admin_fields(
        self, mock_user_service: UserService
    ) -> None:
        """Should update full_name and is_active in a single call."""
        user_id = uuid4()
        admin_id = uuid4()
        existing = _make_user_mock(id=user_id, full_name="Old", is_active=True)
        updated = _make_user_mock(id=user_id, full_name="New", is_active=False)

        mock_user_service.user_repository.get = AsyncMock(return_value=existing)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        data = UserUpdate.model_construct(full_name="New", is_active=False)
        result = await mock_user_service.update(user_id, data, updated_by=admin_id)

        assert result.full_name == "New"
        assert result.is_active is False
        mock_user_service.user_repository.update.assert_awaited_once_with(
            user_id, {"full_name": "New", "is_active": False}
        )

    @pytest.mark.asyncio
    async def test_update_no_fields_returns_existing(
        self, mock_user_service: UserService
    ) -> None:
        """Should return the existing user when no update fields are provided."""
        user_id = uuid4()
        admin_id = uuid4()
        existing = _make_user_mock(id=user_id)

        mock_user_service.user_repository.get = AsyncMock(return_value=existing)

        data = UserUpdate.model_construct()
        result = await mock_user_service.update(user_id, data, updated_by=admin_id)

        assert result is existing
        mock_user_service.user_repository.update.assert_not_called()
        mock_user_service.audit_repository.log_user_action_safe.assert_not_called()

    @pytest.mark.asyncio
    async def test_an_administrator_email_change_tells_the_current_address(
        self, mock_user_service: UserService, mails: MagicMock
    ) -> None:
        """The owner hears that an administrator asked for the change."""
        user_id = uuid4()
        existing = _make_user_mock(id=user_id, email="old@example.com")
        updated = _make_user_mock(
            id=user_id, email="old@example.com", pending_email="new@example.org"
        )
        mock_user_service.user_repository.get = AsyncMock(return_value=existing)
        mock_user_service.user_repository.get_by_email = AsyncMock(return_value=None)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        data = UserUpdate.model_construct(email="new@example.org")
        await mock_user_service.update(user_id, data, updated_by=uuid4())

        mails.notice.delay.assert_called_once()
        sent = mails.notice.delay.call_args.kwargs
        assert sent["to_email"] == "old@example.com"
        assert sent["context"]["masked_email"] == "***@example.org"
        assert sent["context"]["by_administrator"] is True


# UserServiceError


class TestUserServiceErrors:
    """Tests for UserServiceError scenarios."""

    @pytest.mark.asyncio
    async def test_update_duplicate_email_raises_error(
        self, mock_user_service: UserService
    ) -> None:
        """Should raise UserServiceError when updating to an already-taken email."""
        user_id = uuid4()
        admin_id = uuid4()
        existing = _make_user_mock(id=user_id, email="old@example.com")
        conflicting = _make_user_mock(id=uuid4(), email="taken@example.com")

        mock_user_service.user_repository.get = AsyncMock(return_value=existing)
        mock_user_service.user_repository.get_by_email = AsyncMock(
            return_value=conflicting
        )

        data = UserUpdate.model_construct(email="taken@example.com")

        with pytest.raises(UserServiceError, match="Email already in use"):
            await mock_user_service.update(user_id, data, updated_by=admin_id)

        mock_user_service.user_repository.update.assert_not_called()

    @pytest.mark.asyncio
    async def test_update_same_email_no_conflict_check(
        self, mock_user_service: UserService
    ) -> None:
        """Should not check for duplicates when the email is unchanged."""
        user_id = uuid4()
        admin_id = uuid4()
        existing = _make_user_mock(id=user_id, email="same@example.com")
        updated = _make_user_mock(id=user_id, email="same@example.com")

        mock_user_service.user_repository.get = AsyncMock(return_value=existing)
        mock_user_service.user_repository.update = AsyncMock(return_value=updated)
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        data = UserUpdate.model_construct(email="same@example.com")
        result = await mock_user_service.update(user_id, data, updated_by=admin_id)

        assert result.email == "same@example.com"
        mock_user_service.user_repository.get_by_email.assert_not_called()
        mock_user_service.user_repository.update.assert_awaited_once()


class TestExportIsComplete:
    """An Article 20 export must not quietly leave data out.

    `list()` defaults to `limit=20` and nothing overrode it, so a user
    with more than twenty API keys received the first twenty and no
    indication the rest existed. The audit cap is deliberate, but it was
    equally silent.
    """

    @pytest.mark.asyncio
    async def test_every_api_key_is_exported(
        self, mock_user_service: UserService, mock_session: MagicMock
    ) -> None:
        """More keys than one page must still all come back.

        Args:
            mock_user_service: Service with mocked repositories.
            mock_session: Mocked database session.
        """
        user = _make_user_mock(email="many-keys@example.com")
        mock_user_service.audit_repository.get_by_actor = AsyncMock(
            return_value=([], 0)
        )
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        total = 250

        def _make_key(index: int) -> MagicMock:
            key = MagicMock()
            key.name = f"key-{index}"
            key.description = None
            key.scopes = []
            key.is_active = True
            key.created_at = datetime.now(UTC)
            key.last_used_at = None
            key.expires_at = None
            return key

        all_keys = [_make_key(index) for index in range(total)]

        async def _list(**kwargs: object) -> tuple[list[MagicMock], int]:
            skip = int(kwargs.get("skip", 0))  # type: ignore[arg-type]
            limit = int(kwargs.get("limit", 20))  # type: ignore[arg-type]
            return all_keys[skip : skip + limit], total

        mock_api_key_repo = MagicMock()
        mock_api_key_repo.list = AsyncMock(side_effect=_list)

        with patch(
            "app.repositories.api_key_repository.APIKeyRepository",
            return_value=mock_api_key_repo,
        ):
            result = await mock_user_service.export_my_data(user)

        assert len(result["api_keys"]) == total
        assert result["api_keys"][-1]["name"] == "key-249"

    @pytest.mark.asyncio
    async def test_a_truncated_activity_log_says_so(
        self, mock_user_service: UserService, mock_session: MagicMock
    ) -> None:
        """The recipient must be able to tell the export is partial.

        Args:
            mock_user_service: Service with mocked repositories.
            mock_session: Mocked database session.
        """
        user = _make_user_mock(email="busy@example.com")

        log = MagicMock()
        log.action = "login"
        log.resource_type = "user"
        log.resource_id = str(user.id)
        log.status = "success"
        log.created_at = datetime.now(UTC)

        mock_user_service.audit_repository.get_by_actor = AsyncMock(
            return_value=([log] * 500, 4321)
        )
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        mock_api_key_repo = MagicMock()
        mock_api_key_repo.list = AsyncMock(return_value=([], 0))

        with patch(
            "app.repositories.api_key_repository.APIKeyRepository",
            return_value=mock_api_key_repo,
        ):
            result = await mock_user_service.export_my_data(user)

        assert result["activity_total"] == 4321
        assert result["activity_truncated"] is True

    @pytest.mark.asyncio
    async def test_a_complete_activity_log_is_not_flagged(
        self, mock_user_service: UserService, mock_session: MagicMock
    ) -> None:
        """The flag must not cry wolf on a complete export.

        Args:
            mock_user_service: Service with mocked repositories.
            mock_session: Mocked database session.
        """
        user = _make_user_mock(email="quiet@example.com")
        mock_user_service.audit_repository.get_by_actor = AsyncMock(
            return_value=([], 0)
        )
        mock_user_service.audit_repository.log_user_action_safe = AsyncMock()

        mock_api_key_repo = MagicMock()
        mock_api_key_repo.list = AsyncMock(return_value=([], 0))

        with patch(
            "app.repositories.api_key_repository.APIKeyRepository",
            return_value=mock_api_key_repo,
        ):
            result = await mock_user_service.export_my_data(user)

        assert result["activity_truncated"] is False


class TestSearchHonoursFilters:
    """A search must still respect the filters alongside it.

    `filters` was assembled from `is_active` and `role` and then dropped
    entirely on the search branch, so `?search=x&is_active=false` returned
    active users too. Nothing in the response showed the filter had been
    ignored.
    """

    @pytest.mark.asyncio
    async def test_is_active_is_passed_to_search(
        self, mock_user_service: UserService
    ) -> None:
        """A search combined with `is_active` must forward it.

        Args:
            mock_user_service: Service with mocked repositories.
        """
        mock_user_service.user_repository.search = AsyncMock(return_value=([], 0))

        await mock_user_service.list_users(search="john", is_active=False)

        mock_user_service.user_repository.search.assert_awaited_once_with(
            "john", skip=0, limit=20, filters={"is_active": False}
        )

    @pytest.mark.asyncio
    async def test_role_is_passed_to_search(
        self, mock_user_service: UserService
    ) -> None:
        """A search combined with `role` must forward it too.

        Args:
            mock_user_service: Service with mocked repositories.
        """
        mock_user_service.user_repository.search = AsyncMock(return_value=([], 0))

        await mock_user_service.list_users(search="john", role=UserRole.SUPERUSER)

        mock_user_service.user_repository.search.assert_awaited_once_with(
            "john", skip=0, limit=20, filters={"role": UserRole.SUPERUSER}
        )
