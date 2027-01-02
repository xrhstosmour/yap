"""User model for authentication and authorization.

This module defines the User model with support for password-based
authentication and role-based access control.
"""

from __future__ import annotations

import enum
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID
from uuid import uuid4

from pydantic import EmailStr
from sqlalchemy import event
from sqlalchemy.orm import relationship
from sqlmodel import Enum as SAEnum
from sqlmodel import Field
from sqlmodel import Index
from sqlmodel import Relationship
from sqlmodel import text

from app.core.encryption import EncryptedString
from app.core.encryption import crypto
from app.core.security import is_password_usable
from app.models.base import BaseModel

if TYPE_CHECKING:
    from app.models.api_key import APIKey
    from app.models.oauth_account import OAuthAccount
    from app.models.tenant import Tenant


class UserRole(enum.StrEnum):
    """Enumeration of user roles for role-based access control."""

    SUPERUSER = "superuser"
    USER = "user"


class User(BaseModel, table=True):
    """User model for authentication.

    Represents a user in the system with password-based authentication.
    Users belong to a tenant (organization) and can have API keys and
    linked OAuth accounts.

    Attributes:
        id: UUID primary key
        email: Unique email address. Encrypted at rest (`EncryptedString`);
            reads/writes are transparent plain text. `email_hash` is a
            deterministic HMAC of the address, used for equality lookups
            (e.g. login) and to enforce uniqueness, since ciphertext is
            randomised and cannot be compared or indexed directly.
        email_hash: Deterministic HMAC-SHA256 hash of `email`, unique among
            live accounts. See `CryptoService.hash_for_search()`. Exception: when
            `email` is cleared to `""` (GDPR erasure), a random token is
            salted in instead, so repeated erasures don't collide on this
            unique column, see `_sync_email_hash`.
        full_name: User's display name. Left unencrypted, see note below.
        username: Unique handle other people find and mention this user by.
        username_normalized: Accent-folded lowercase form of `username`,
            used for the uniqueness check and for fuzzy handle search.
        erased_username_hash: HMAC-SHA256 hash of the handle an erased
            account held, which keeps it reserved once the handle is gone.
        bio: Short free-text description the user writes about themselves.
        avatar_file_id: The file holding this user's avatar, if any.
        phone: Phone number in E.164 format. Encrypted at rest, same
            pattern as `email`. `phone_hash` enables exact-match lookups.
        phone_hash: Deterministic HMAC-SHA256 hash of `phone`, indexed.
        hashed_password: Bcrypt hash of the password
        is_active: Whether the user can log in
        role: User role for access control (superuser, user)
        is_verified: Whether email has been verified
        is_2fa_enabled: Whether TOTP 2FA is enabled
        totp_secret_encrypted: Encrypted TOTP secret for 2FA enrollment/login
        totp_confirmed_at: Timestamp when TOTP enrollment was confirmed
        tenant_id: Organization this user belongs to
        created_at: Account creation timestamp
        updated_at: Last modification timestamp
        deleted_at: Soft delete timestamp

    Relationships:
        tenant: The organization this user belongs to
        api_keys: API keys owned by this user
        oauth_accounts: Linked OAuth provider accounts

    Note:
        `full_name` is intentionally NOT encrypted. It backs the
        greeklish/trigram fuzzy search in `UserRepository.search()`
        (`app/core/search.py`), which requires substring/similarity
        matching directly in SQL. Fernet ciphertext is randomised per
        value, so encrypted text cannot support trigram or full-text
        search, only exact-match lookups via a deterministic HMAC hash
        (as used for `email`/`phone`) are possible on encrypted columns.
        Encrypting `full_name` would require dropping name search
        entirely or building a bespoke searchable-encryption scheme
        (e.g. per-token HMAC blind indexing), which is out of scope here.
    """

    __tablename__ = "users"  # pyright: ignore[reportAssignmentType]

    __table_args__ = (
        # Live accounts only, so an address is free again once its account
        # is deleted, which is what the lookups already answer.
        Index(
            "uq_users_email_hash_live",
            "email_hash",
            unique=True,
            postgresql_where=text("deleted_at IS NULL"),
        ),
        # On the folded form, so two spellings of one handle cannot both
        # land when they are claimed at the same moment. Deleted accounts
        # count too: whoever took the handle of one would pass as its owner.
        Index(
            "uq_users_username_normalized",
            "username_normalized",
            unique=True,
        ),
        # Not unique: an erasure must never fail because of it.
        Index(
            "ix_users_erased_username_hash",
            "erased_username_hash",
            postgresql_where=text("erased_username_hash IS NOT NULL"),
        ),
        # Handle search matches partial and misspelt input, so it needs
        # trigrams rather than the plain index a unique constraint gives.
        Index(
            "ix_users_username_normalized_trigram",
            "username_normalized",
            postgresql_using="gin",
            postgresql_ops={"username_normalized": "gin_trgm_ops"},
        ),
    )

    email: EmailStr = Field(
        nullable=False,
        max_length=255,
        sa_type=EncryptedString(512),  # type: ignore[call-overload]
    )

    email_hash: str = Field(
        nullable=False,
        max_length=64,
    )

    # The address an email change is moving to, kept apart from `email`
    # until its link is opened, so an address nobody has proven never finds
    # the account. Nothing looks it up, so it has no hash.
    pending_email: EmailStr | None = Field(
        default=None,
        nullable=True,
        max_length=255,
        sa_type=EncryptedString(512),  # type: ignore[call-overload]
    )

    full_name: str | None = Field(
        default=None,
        max_length=255,
    )

    # The handle other people search for and mention. Nullable because an
    # OAuth sign up has no chance to pick one before the account exists,
    # and demanding one at that moment would break the flow.
    username: str | None = Field(
        default=None,
        nullable=True,
        min_length=3,
        max_length=32,
    )

    # Accent-folded and lowercased, so a handle cannot be claimed twice in
    # two spellings and a search that drops accents still resolves.
    # Written by the repository and the service, never by the client.
    username_normalized: str | None = Field(
        default=None,
        nullable=True,
        max_length=32,
    )

    # Written once, by the erasure that clears the handle, and never read
    # back as a name: it only answers whether a handle was ever taken.
    erased_username_hash: str | None = Field(
        default=None,
        nullable=True,
        max_length=64,
    )

    bio: str | None = Field(default=None, nullable=True, max_length=500)

    # Deliberately not a foreign key. `files.uploaded_by` already points at
    # `users`, so a constraint back the other way makes the two tables
    # mutually dependent, which breaks schema creation ordering. An avatar
    # is a soft reference anyway: if the file goes the avatar stops
    # resolving, and deleting a file should never be blocked by a user row.
    avatar_file_id: UUID | None = Field(
        default=None,
        nullable=True,
    )

    phone: str | None = Field(
        default=None,
        max_length=16,
        nullable=True,
        sa_type=EncryptedString(255),  # type: ignore[call-overload]
    )

    phone_hash: str | None = Field(
        default=None,
        index=True,
        nullable=True,
        max_length=64,
    )

    hashed_password: str = Field(
        nullable=False,
        max_length=255,
    )

    is_active: bool = Field(default=True, nullable=False)

    role: UserRole = Field(
        default=UserRole.USER,
        nullable=False,
        sa_type=SAEnum(
            UserRole,
            values_callable=lambda e: [m.value for m in e],
        ),  # type: ignore[call-overload]
    )

    is_verified: bool = Field(default=False, nullable=False)

    token_version: int = Field(default=1, nullable=False)

    is_2fa_enabled: bool = Field(default=False, nullable=False)

    totp_secret_encrypted: str | None = Field(
        default=None,
        nullable=True,
        max_length=500,
    )

    totp_confirmed_at: datetime | None = Field(
        default=None,
        nullable=True,
    )

    # Multi-tenancy.
    tenant_id: UUID | None = Field(
        default=None,
        nullable=True,
        index=True,
        foreign_key="tenants.id",
    )

    # Relationships.
    tenant: Tenant = Relationship(
        sa_relationship=relationship(
            "Tenant",
            back_populates="users",
            lazy="selectin",
        ),
    )

    # Collections are `raise`, not `selectin`: eager-loading them made every
    # `User` fetch drag in unbounded child tables nothing reads. Ask for one
    # explicitly where it is genuinely needed:
    #
    #     select(User).options(selectinload(User.api_keys))
    api_keys: list[APIKey] = Relationship(
        sa_relationship=relationship(
            "APIKey",
            back_populates="user",
            lazy="raise",
        ),
    )

    oauth_accounts: list[OAuthAccount] = Relationship(
        sa_relationship=relationship(
            "OAuthAccount",
            back_populates="user",
            lazy="raise",
        ),
    )

    @property
    def has_password(self) -> bool:
        """Whether a password can sign this account in.

        False for an account made by a social sign in, which was given a
        hash no password matches.
        """
        return is_password_usable(self.hashed_password)


@event.listens_for(User.email, "set")
def _sync_email_hash(
    target: User, value: str | None, oldvalue: object, initiator: object
) -> None:
    """Keep `email_hash` in sync whenever `email` is assigned.

    Fires on every attribute assignment, including model construction
    (`User(email=...)`) and `setattr()`, so callers never compute the
    search hash themselves. Does not fire on ORM load, the hash is
    read back as its own column value there.

    `email_hash` is `nullable=False`, unlike `phone_hash`, so an empty
    string is hashed rather than skipped: `email_hash` must always reflect
    the current `email`, including a caller clearing it to `""` (e.g. a
    GDPR erasure flow). Skipping that assignment would leave `email_hash`
    pointing at the erased value's hash, silently defeating the erasure.
    Only `None` is skipped, since `hash_for_search` takes a `str` and
    `email` is only ever `None` transiently, before pydantic validation
    has run.

    The empty string is handled separately from a real address:
    `hash_for_search("")` is deterministic, so every erased account would
    share one hash, and two of them cleared before they are marked deleted
    would hit the unique index on live accounts. A fresh random token is
    salted in instead, so each erasure still produces a hash that does not
    trace back to the real email, and no two are alike.
    """
    if value is not None:
        target.email_hash = (
            crypto.hash_for_email(value)
            if value
            else crypto.hash_for_search(f"erased:{uuid4()}")
        )


@event.listens_for(User.phone, "set")
def _sync_phone_hash(
    target: User, value: str | None, oldvalue: object, initiator: object
) -> None:
    """Keep `phone_hash` in sync whenever `phone` is assigned. See `_sync_email_hash`."""
    target.phone_hash = crypto.hash_for_search(value) if value else None
