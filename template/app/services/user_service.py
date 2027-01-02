"""User service for user management.

This module provides the UserService class for
user-related operations.
"""

from __future__ import annotations

import asyncio
import secrets
from datetime import UTC
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlmodel import delete as sa_delete
from sqlmodel import select
from sqlmodel import update as sa_update
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import SYSTEM_TENANT_ID
from app.core.email import mask_email
from app.core.encryption import crypto
from app.core.encryption import encrypted_column_names
from app.core.logging import get_logger
from app.core.security import TokenRateLimitError
from app.core.security import generate_password_hash
from app.core.security import is_password_usable
from app.core.security import purge_user_tokens
from app.core.security import revoke_apple_token
from app.core.security import verify_password
from app.core.settings import settings
from app.core.storage import delete_object
from app.models.api_key import APIKey
from app.models.audit_log import AuditAction
from app.models.audit_log import AuditLog
from app.models.file import File
from app.models.oauth_account import OAuthAccount
from app.models.oauth_account import OAuthProvider
from app.models.totp_recovery_code import TotpRecoveryCode
from app.models.user import User
from app.models.user import UserRole
from app.models.webauthn_credential import WebAuthnCredential
from app.repositories.audit_repository import AuditLogRepository
from app.repositories.user_repository import UserRepository
from app.schemas.user import UserCreate
from app.schemas.user import UserUpdate
from app.schemas.user import UserUpdateMe
from app.services.auth_service import AuthService
from app.services.personal_data_service import PersonalDataService
from app.services.username import UsernameTakenError
from app.services.username import resolve_username_change

logger = get_logger("service.user")

# GDPR export sizing. `_EXPORT_PAGE_SIZE` only sets how many API keys are
# fetched per round trip, never how many are returned: `export_my_data`
# pages until it has them all. `_ACTIVITY_EXPORT_LIMIT` is a real cap, and
# the export says so when it bites.
_EXPORT_PAGE_SIZE = 100
_ACTIVITY_EXPORT_LIMIT = 500

# Fields whose new value must not be written raw into `AuditLog.changes`,
# an unencrypted JSON column. Derived from `User`'s `EncryptedString`
# columns rather than hand-maintained, so it can't drift from the model's
# actual PII columns the way a literal set could.
_PII_UPDATE_FIELDS = encrypted_column_names(User)


class UserServiceError(Exception):
    """Base exception for user service errors."""

    pass


class EmailTakenError(UserServiceError):
    """Another account already holds the address.

    Its own class so the self-service route can name the cause in a code a
    client reads, where every other refusal stays a plain sentence.
    """


class UserService:
    """Service for user operations.

    Handles user management including creation, updates,
    and profile management.
    """

    def __init__(self, session: AsyncSession) -> None:
        """Initialize user service.

        Args:
            session: Async database session
        """
        self.session = session
        self.user_repository = UserRepository(session)
        self.audit_repository = AuditLogRepository(session)
        self.personal_data = PersonalDataService(session)

    async def get_by_id(self, user_id: UUID) -> User | None:
        """Get user by ID.

        Args:
            user_id: User's UUID

        Returns:
            User or None
        """
        return await self.user_repository.get(user_id)

    async def get_by_email(self, email: str) -> User | None:
        """Get user by email.

        Args:
            email: User's email

        Returns:
            User or None
        """
        return await self.user_repository.get_by_email(email)

    async def list_users(
        self,
        skip: int = 0,
        limit: int = 20,
        is_active: bool | None = None,
        role: UserRole | None = None,
        search: str | None = None,
    ) -> tuple[list[User], int]:
        """List users with filtering.

        Args:
            skip: Pagination offset
            limit: Maximum results
            is_active: Filter by active status
            role: Filter by user role
            search: Search in email/name

        Returns:
            Tuple of (users, total_count)
        """
        filters: dict[str, object] = {}
        if is_active is not None:
            filters["is_active"] = is_active
        if role is not None:
            filters["role"] = role

        if search:
            # `filters` goes through here too. It used to be built above and
            # then dropped on this branch, so `?search=x&is_active=false`
            # quietly ignored `is_active` and returned active users as well.
            # An admin filtering a list has no way to see that happen.
            return await self.user_repository.search(
                search,
                skip=skip,
                limit=limit,
                filters=filters or None,
            )

        users, total = await self.user_repository.list(
            skip=skip,
            limit=limit,
            filters=filters if filters else None,
        )
        return list(users), total

    async def create(
        self,
        data: UserCreate,
        created_by: UUID | None = None,
        creator_tenant_id: UUID | None = None,
    ) -> User:
        """Create a new user.

        Args:
            data: User creation data
            created_by: UUID of user creating this account
            creator_tenant_id: Tenant of the user making this request. A
                caller outside the system tenant may only create users
                inside their own tenant, a client-supplied `data.tenant_id`
                pointing elsewhere is rejected rather than honored, which
                would otherwise let a tenant-scoped superuser plant a user
                (including another superuser) in a foreign tenant. `None`
                is treated as "not a platform admin" (fail closed), not
                coalesced to `SYSTEM_TENANT_ID`, since `User.tenant_id` is
                nullable at the type level and silently promoting a caller
                with no known tenant to platform-admin would be a
                privilege escalation in its own right.

        Returns:
            Created User

        Raises:
            UserServiceError: If the email is already in use, or a
                tenant-scoped caller requests a foreign `tenant_id`.
        """
        # Check email exists.
        if await self.user_repository.email_exists(data.email):
            raise EmailTakenError("Email already in use")

        caller_is_platform_admin = creator_tenant_id == SYSTEM_TENANT_ID
        if (
            data.tenant_id is not None
            and not caller_is_platform_admin
            and data.tenant_id != creator_tenant_id
        ):
            raise UserServiceError("Cannot create a user in another tenant")

        # Create user.
        role = UserRole(data.role) if data.role else UserRole.USER
        password_hash = await asyncio.to_thread(generate_password_hash, data.password)
        user = await self.user_repository.create_user(
            email=data.email,
            password_hash=password_hash,
            full_name=data.full_name,
            tenant_id=data.tenant_id or creator_tenant_id or SYSTEM_TENANT_ID,
            role=role,
        )

        # Log creation.
        await self.audit_repository.log_user_action_safe(
            action=AuditAction.USER_CREATE,
            user_id=user.id,
            tenant_id=user.tenant_id or SYSTEM_TENANT_ID,
            email=user.email,
            resource_type="user",
            resource_id=str(user.id),
            metadata={"created_by": str(created_by) if created_by else None},
        )

        logger.info("user_created", user_id=str(user.id))

        return user

    async def update(
        self,
        user_id: UUID,
        data: UserUpdate,
        updated_by: UUID,
    ) -> User | None:
        """Update a user.

        Args:
            user_id: User's UUID
            data: Update data
            updated_by: UUID of user making update

        Returns:
            Updated User or None
        """
        user = await self.user_repository.get(user_id)
        if not user:
            return None

        # Build update dict.
        update_data: dict[str, str | bool] = {}
        if data.email is not None:
            update_data["email"] = data.email
        if data.full_name is not None:
            update_data["full_name"] = data.full_name
        if data.is_active is not None:
            update_data["is_active"] = data.is_active
        if data.role is not None:
            update_data["role"] = data.role

        # A new address waits in `pending_email` until its link is opened.
        email_pending = (
            data.email is not None
            and data.email != user.email
            and await self._is_new_address(user, data.email)
        )
        if email_pending:
            update_data["pending_email"] = update_data.pop("email")

        if update_data:
            updated_user = await self.user_repository.update(user_id, update_data)
            if not updated_user:
                return None
            user = updated_user
            if email_pending:
                await self._request_email_change(user, by_administrator=True)

            # Log update. `changes` lands in `AuditLog.changes`, a plain
            # unencrypted JSON column, so PII values (e.g. the new email)
            # are redacted before logging rather than stored raw.
            audit_changes = {
                key: "[REDACTED]" if key in _PII_UPDATE_FIELDS else value
                for key, value in update_data.items()
            }
            await self.audit_repository.log_user_action_safe(
                action=AuditAction.USER_UPDATE,
                user_id=updated_by,
                tenant_id=user.tenant_id or SYSTEM_TENANT_ID,
                email=user.email,
                resource_type="user",
                resource_id=str(user_id),
                changes=audit_changes,
            )

        return user

    async def update_profile(
        self,
        user: User,
        data: UserUpdateMe,
    ) -> User:
        """Update own profile.

        Supports updating name, handle, bio, avatar, email, phone, and
        password with proper verification. A new password needs the
        current_password, and so does a new email when the account has a
        password. A new email waits in `pending_email` until its link is
        opened, and a new password cancels a change still waiting.

        Args:
            user: Current user
            data: Update data

        Returns:
            Updated User

        Raises:
            UserServiceError: On validation failure, email conflict, or a
                handle somebody else already holds.
        """
        update_data: dict[str, object] = {}
        if data.email is not None:
            update_data["email"] = data.email
        if data.full_name is not None:
            update_data["full_name"] = data.full_name
        if "phone" in data.model_fields_set:
            update_data["phone"] = data.phone
        if "bio" in data.model_fields_set:
            update_data["bio"] = data.bio
        if "avatar_file_id" in data.model_fields_set:
            update_data["avatar_file_id"] = data.avatar_file_id
        if data.username is not None:
            try:
                update_data.update(
                    await resolve_username_change(
                        self.user_repository,
                        user.id,
                        data.username,
                    )
                )
            except UsernameTakenError as error:
                raise UserServiceError(str(error)) from error

        email_changing = isinstance(data.email, str) and data.email != user.email
        password_changing = data.new_password is not None

        # An account made by a Google or Apple sign in has no password to
        # give, so its email change rests on the step-up in `update_me`
        # alone, a recent sign in or its authenticator code.
        if password_changing or (
            email_changing and is_password_usable(user.hashed_password)
        ):
            if not data.current_password:
                raise UserServiceError("Current password is required for this change")
            if not await asyncio.to_thread(
                verify_password, data.current_password, user.hashed_password
            ):
                raise UserServiceError("Current password is incorrect")

        # A new address waits in `pending_email` until its link is opened.
        # A new password cancels a change still waiting, as a reset does,
        # since that is how the owner takes back an account somebody else
        # changed.
        email_pending = (
            data.email is not None
            and data.email != user.email
            and await self._is_new_address(user, data.email)
        )
        if email_pending:
            update_data["pending_email"] = update_data.pop("email")
        elif password_changing and user.pending_email is not None:
            update_data["pending_email"] = None

        # Hash new password if provided.
        if password_changing:
            update_data["hashed_password"] = await asyncio.to_thread(
                generate_password_hash,
                data.new_password,  # type: ignore[arg-type]
            )
            # `User.token_version + 1` (the class attribute, a SQL expression)
            # rather than `user.token_version + 1` (the loaded instance's
            # possibly-stale Python value): a concurrent request bumping the
            # same counter from the same starting value would otherwise lose
            # one of the two increments, and token_version exists specifically
            # to invalidate every outstanding session on a password change, so
            # an under-count there is a stale-token bug, not just a cosmetic one.
            update_data["token_version"] = User.token_version + 1

        if update_data:
            updated_user = await self.user_repository.update(user.id, update_data)
            if updated_user is None:
                return user
            # The purge revokes verification links too, so it runs before
            # the new one goes out.
            if password_changing:
                await purge_user_tokens(user.id)
            if email_pending:
                await self._request_email_change(updated_user)

        refreshed_user = await self.user_repository.get(user.id)
        return refreshed_user or user

    async def _is_new_address(self, user: User, email: str) -> bool:
        """Whether moving `user` to `email` has to wait for its link.

        Lookups ignore letter case, so the account's own address typed in
        another case finds the account itself. That one applies at once,
        there is nothing new to prove.

        Args:
            user: The user changing address.
            email: The address asked for.

        Returns:
            True when no account holds the address yet.

        Raises:
            EmailTakenError: If another account holds the address.
        """
        existing = await self.user_repository.get_by_email(email)
        if existing and existing.id != user.id:
            raise EmailTakenError("Email already in use")
        return existing is None

    async def _request_email_change(
        self, user: User, *, by_administrator: bool = False
    ) -> None:
        """Tell the current address of the change, then mail the new one its link.

        Called once `user.pending_email` holds the new address. Links mailed
        to the current address stay good, it is still the account's address
        until the new one is proven, see `AuthService.verify_user`. The
        per-user cooldown on verification mail is swallowed, as elsewhere,
        the person can ask again from `POST /auth/send-verification-email`.
        The notice goes first and never raises, so the owner hears of a
        request even when its link cannot go out.

        Args:
            user: The user, with the new address pending.
            by_administrator: Whether an administrator asked for the change,
                which the notice tells the owner.
        """
        self._send_email_change_notice(user, by_administrator=by_administrator)
        try:
            await AuthService(self.session).send_verification_email(user)
        except TokenRateLimitError:
            logger.info("verification_email_throttled", user_id=str(user.id))

    def _send_email_change_notice(self, user: User, *, by_administrator: bool) -> None:
        """Tell the account's current address that a change of email waits.

        Moving the address moves where password resets go, so this mail is how
        the owner hears of a change they did not ask for, while a reset from
        this address can still cancel it. The new address is masked, since the
        current mailbox may no longer be the owner's, and the mail holds no
        name and nothing to click. A failed dispatch is logged and the change
        still waits for its link.

        Args:
            user: The user, with the new address pending.
            by_administrator: Whether an administrator asked for the change.
        """
        from app.tasks.email import send_template_email_task

        subject = f"A request to change your email, {settings.PRODUCT_NAME}"
        try:
            send_template_email_task.delay(
                to_email=user.email,
                subject=subject,
                template_name="email_change_notice.html",
                context={
                    "by_administrator": by_administrator,
                    "masked_email": mask_email(str(user.pending_email)),
                    "project": settings.PRODUCT_NAME,
                },
            )
        except Exception:
            logger.warning(
                "email_task_dispatch_failed", user_id=str(user.id), subject=subject
            )

    async def delete(
        self,
        user_id: UUID,
        deleted_by: UUID,
    ) -> bool:
        """Delete a user (soft delete).

        Args:
            user_id: User's UUID
            deleted_by: UUID of user making deletion

        Returns:
            True if deleted
        """
        user = await self.user_repository.get(user_id)
        if not user:
            return False

        await self.user_repository.delete(user_id)

        # Log deletion.
        await self.audit_repository.log_user_action_safe(
            action=AuditAction.USER_DELETE,
            user_id=deleted_by,
            tenant_id=user.tenant_id or SYSTEM_TENANT_ID,
            email=user.email,
            resource_type="user",
            resource_id=str(user_id),
        )

        logger.info("user_deleted", user_id=str(user_id))

        return True

    async def delete_me(self, user: User) -> None:
        """Self-service account deletion (GDPR Article 17).

        Revokes all API keys, anonymizes personal fields (email, phone,
        full_name, hashed_password, username, avatar), keeping only a hash
        of the username so nobody else can take it, clears 2FA (TOTP
        secret, recovery codes, WebAuthn credentials), deletes every file
        the account uploaded along with its stored bytes, drops the email
        from the account's audit entries, unlinks every OAuth provider and
        revokes the Sign in with Apple authorization, soft-deletes the
        account, and increments `token_version` to immediately invalidate
        all outstanding JWTs. Logs the deletion in the audit trail, by id
        only.

        Args:
            user: The authenticated user requesting deletion.
        """
        tenant_id = user.tenant_id or SYSTEM_TENANT_ID
        now = datetime.now(UTC)

        # Wrap deletion in a savepoint so API key revocation and
        # anonymization are atomic, if either fails, both roll back.
        async with self.session.begin_nested():
            # Revoke all active API keys so key-based auth stops working immediately.
            await self.session.exec(
                sa_update(APIKey)
                .where(
                    APIKey.user_id == user.id,  # type: ignore[arg-type]
                    APIKey.deleted_at.is_(None),  # type: ignore[union-attr]
                )
                .values(deleted_at=now)
            )

            # Hard-delete 2FA credential material. This is not soft-deleted
            # like the account itself, an erasure request means it should
            # stop existing, not just stop being queried.
            await self.session.exec(
                sa_delete(TotpRecoveryCode).where(
                    TotpRecoveryCode.user_id == user.id  # type: ignore[arg-type]
                )
            )
            await self.session.exec(
                sa_delete(WebAuthnCredential).where(
                    WebAuthnCredential.user_id == user.id  # type: ignore[arg-type]
                )
            )

            # The links hold the provider's email and the refresh tokens, so
            # they go, which also lets the same provider identity sign up
            # again. Apple's tokens are kept aside to revoke once the rows
            # are gone.
            links = list(
                (
                    await self.session.exec(
                        select(OAuthAccount).where(
                            OAuthAccount.user_id == user.id  # type: ignore[arg-type]
                        )
                    )
                ).all()
            )
            apple_tokens = [
                (link.refresh_token, link.refresh_token_client_id)
                for link in links
                if link.provider == OAuthProvider.APPLE
                and link.refresh_token
                and link.refresh_token_client_id
            ]
            await self.session.exec(
                sa_delete(OAuthAccount).where(
                    OAuthAccount.user_id == user.id  # type: ignore[arg-type]
                )
            )

            # Anonymize personal fields to satisfy GDPR Article 17 right to erasure.
            # `phone`/`email` reassignment here goes through `User.update()`,
            # which sets attributes on a loaded instance rather than issuing a
            # bare SQL UPDATE, so the `phone_hash`/`email_hash` sync listeners
            # still fire and those hashes get anonymized too, not just the
            # plaintext columns.
            anonymized_email = f"deleted_{user.id}@deleted.invalid"
            placeholder_hash = await asyncio.to_thread(
                generate_password_hash, secrets.token_urlsafe(32)
            )
            await self.user_repository.update(
                user.id,
                {
                    "email": anonymized_email,
                    "pending_email": None,
                    "phone": None,
                    "full_name": None,
                    "hashed_password": placeholder_hash,
                    "is_2fa_enabled": False,
                    "totp_secret_encrypted": None,
                    "totp_confirmed_at": None,
                    "token_version": User.token_version + 1,
                    # A handle and a face identify a person as surely as an
                    # email does. The hash keeps the handle from going to
                    # somebody who would pass as its owner.
                    "username": None,
                    "username_normalized": None,
                    "erased_username_hash": (
                        crypto.hash_for_search(user.username_normalized)
                        if user.username_normalized
                        else user.erased_username_hash
                    ),
                    "avatar_file_id": None,
                },
            )

            # Every file this account uploaded is its own, the dedup key is
            # per uploader, so none of it is shared with anybody else.
            files = list(
                (
                    await self.session.exec(
                        select(File).where(
                            File.uploaded_by == user.id,  # type: ignore[arg-type]
                            File.deleted_at.is_(None),  # type: ignore[union-attr]
                        )
                    )
                ).all()
            )
            if files:
                await self.session.exec(
                    sa_update(File)
                    .where(File.id.in_([file.id for file in files]))  # type: ignore[attr-defined]
                    .values(deleted_at=now)
                )

            # The trail of what the account did is kept, but no longer says
            # whose email it was.
            await self.session.exec(
                sa_update(AuditLog)
                .where(AuditLog.actor_id == str(user.id))  # type: ignore[arg-type]
                .values(actor_email=None)
            )

            # Soft-delete the record (token already bumped above).
            await self.user_repository.delete(user.id)

        await self._purge_stored_objects(files)
        await self._revoke_apple_authorizations(apple_tokens, user.id)

        await self.audit_repository.log_user_action_safe(
            action=AuditAction.ACCOUNT_DELETION,
            user_id=user.id,
            tenant_id=tenant_id,
            email=None,
            resource_type="user",
            resource_id=str(user.id),
        )

        logger.info("account_self_deleted", user_id=str(user.id))

    async def _purge_stored_objects(self, files: list[File]) -> None:
        """Remove deleted files' bytes from storage, one failure at a time.

        Runs after the rows are gone from every read, so a storage outage
        leaves an orphaned object to find in the log rather than an account
        that cannot be deleted.

        Args:
            files: The file rows whose objects should stop existing.
        """
        for file in files:
            keys = [file.thumbnail_object_key, file.object_key]
            for key in [key for key in keys if key]:
                try:
                    await delete_object(object_key=key, bucket=file.bucket)
                except Exception:
                    logger.warning(
                        "deleted_account_object_left_behind",
                        file_id=str(file.id),
                        exc_info=True,
                    )

    async def _revoke_apple_authorizations(
        self, tokens: list[tuple[str, str]], user_id: UUID
    ) -> None:
        """Revoke a deleted account's Sign in with Apple tokens.

        Like the storage purge, runs once the account is gone, so Apple
        being unreachable leaves a log line to act on rather than an
        account that cannot be deleted.

        Args:
            tokens: Each refresh token with the client it was issued to.
            user_id: The deleted account, for the log.
        """
        for refresh_token, client_id in tokens:
            try:
                await revoke_apple_token(refresh_token, client_id)
            except Exception:
                logger.warning(
                    "deleted_account_apple_token_not_revoked",
                    user_id=str(user_id),
                    exc_info=True,
                )

    async def revoke_all_sessions(
        self,
        user_id: UUID,
        revoked_by: User,
    ) -> bool:
        """Revoke all active JWT sessions for target user.

        Args:
            user_id: User whose sessions are revoked.
            revoked_by: Superuser performing revocation.

        Returns:
            True when user exists and revocation succeeded.
        """
        user = await self.user_repository.get(user_id)
        if not user:
            return False

        await self.user_repository.increment_token_version(user_id)

        tenant_id = user.tenant_id or SYSTEM_TENANT_ID
        await self.audit_repository.log_user_action_safe(
            action=AuditAction.SESSION_REVOKE,
            user_id=revoked_by.id,
            tenant_id=tenant_id,
            email=revoked_by.email,
            resource_type="user",
            resource_id=str(user_id),
            metadata={"revoked_for": str(user_id)},
        )

        logger.info(
            "user_sessions_revoked",
            user_id=str(user_id),
            revoked_by=str(revoked_by.id),
        )

        return True

    async def export_my_data(self, user: User) -> dict[str, Any]:
        """Export all personal data for the user (GDPR Article 20).

        Compiles profile information, API key metadata (no secrets),
        and audit activity into a single portable JSON-serializable
        dict. Logs the export action for compliance.

        Args:
            user: The authenticated user requesting their data.

        Returns:
            JSON-serializable dict containing the user's personal data.
        """
        from app.repositories.api_key_repository import APIKeyRepository

        tenant_id = user.tenant_id or SYSTEM_TENANT_ID

        # Audit activity, capped. Unlike the API keys below this cap is
        # deliberate, an actor's audit trail is unbounded and this response
        # is built in memory. It is reported in the payload rather than
        # applied silently, so the recipient can tell a complete export
        # from a truncated one, which an Article 20 export has to be
        # honest about.
        activity_logs, activity_total = await self.audit_repository.get_by_actor(
            actor_id=str(user.id), skip=0, limit=_ACTIVITY_EXPORT_LIMIT
        )

        profile: dict[str, Any] = {
            "id": str(user.id),
            "email": user.email,
            "pending_email": user.pending_email,
            "full_name": user.full_name,
            "is_active": user.is_active,
            "is_verified": user.is_verified,
            "created_at": user.created_at.isoformat(),
            "updated_at": user.updated_at.isoformat(),
        }

        # Explicitly load API keys since the relationship may not be
        # loaded through the current_user dependency.
        #
        # Paged to completeness. `list()` defaults to `limit=20`, and
        # nothing here overrode it, so a user with more than twenty keys
        # silently got the first twenty and no indication the rest existed.
        # An Article 20 export that quietly omits data is the one thing it
        # cannot be.
        api_key_repo = APIKeyRepository(self.session)
        keys: list[Any] = []
        while True:
            page, total = await api_key_repo.list(
                filters={"user_id": user.id},
                skip=len(keys),
                limit=_EXPORT_PAGE_SIZE,
            )
            keys.extend(page)
            if not page or len(keys) >= total:
                break
        api_keys = [
            {
                "name": k.name,
                "description": k.description,
                "scopes": k.scopes,
                "is_active": k.is_active,
                "created_at": k.created_at.isoformat(),
                "last_used_at": k.last_used_at.isoformat() if k.last_used_at else None,
                "expires_at": k.expires_at.isoformat() if k.expires_at else None,
            }
            for k in keys
        ]

        activity = [
            {
                "action": log.action,
                "resource_type": log.resource_type,
                "resource_id": log.resource_id,
                "status": log.status,
                "created_at": log.created_at.isoformat(),
            }
            for log in activity_logs
        ]

        # Every other row that leads back to the account, the project's
        # tables included, as classified in `app.core.personal_data`.
        personal_data = await self.personal_data.collect(user.id)

        await self.audit_repository.log_user_action_safe(
            action=AuditAction.DATA_EXPORT,
            user_id=user.id,
            tenant_id=tenant_id,
            email=user.email,
            resource_type="user",
            resource_id=str(user.id),
        )

        logger.info("data_exported", user_id=str(user.id))

        return {
            "exported_at": datetime.now(UTC).isoformat(),
            "profile": profile,
            "api_keys": api_keys,
            "activity": activity,
            "activity_total": activity_total,
            "activity_truncated": activity_total > len(activity),
            "account": personal_data["account"],
            "records": personal_data["records"],
        }
