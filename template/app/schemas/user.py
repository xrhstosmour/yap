"""User schemas for request/response validation.

This module defines Pydantic schemas for user-related
operations including creation, updates, and responses.
"""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from pydantic import EmailStr
from pydantic import Field

from app.core.phone_number import PhoneNumberString
from app.core.security import MAX_PASSWORD_BYTES
from app.models.user import UserRole
from app.schemas.base import BaseSchema
from app.schemas.base import PaginatedResponse
from app.schemas.base import PaginationParameters
from app.schemas.base import PasswordString
from app.schemas.base import TextString


class UserBase(BaseSchema):
    """Base user schema with common fields."""

    email: EmailStr = Field(description="User email address")
    full_name: TextString | None = Field(
        default=None, max_length=255, description="Display name"
    )
    username: TextString | None = Field(
        default=None,
        min_length=3,
        max_length=32,
        description="Unique handle other people find this user by",
    )
    bio: TextString | None = Field(
        default=None, max_length=500, description="Short self-description"
    )
    avatar_file_id: UUID | None = Field(
        default=None, description="File holding this user's avatar"
    )
    is_active: bool = Field(default=True, description="Whether user is active")
    role: str = Field(default="user", description="User role")
    is_verified: bool = Field(default=False, description="Whether email is verified")


class UserCreate(UserBase):
    """Schema for creating a new user."""

    password: PasswordString = Field(
        min_length=8, max_length=MAX_PASSWORD_BYTES, description="Password"
    )
    tenant_id: UUID | None = Field(
        default=None, description="Tenant ID (for superuser)"
    )


class UserUpdate(BaseSchema):
    """Schema for updating a user."""

    email: EmailStr | None = Field(default=None, description="Email address")
    full_name: TextString | None = Field(
        default=None, max_length=255, description="Display name"
    )
    is_active: bool | None = Field(default=None, description="Active status")
    role: str | None = Field(default=None, description="User role")


class UserUpdateMe(BaseSchema):
    """Schema for users updating their own profile."""

    full_name: TextString | None = Field(
        default=None, max_length=255, description="Display name"
    )
    username: TextString | None = Field(
        default=None,
        min_length=3,
        max_length=32,
        description="Unique handle other people find you by",
    )
    bio: TextString | None = Field(
        default=None, max_length=500, description="Short self-description"
    )
    avatar_file_id: UUID | None = Field(
        default=None, description="File holding your avatar"
    )
    email: EmailStr | None = Field(default=None, description="Email address")
    phone: PhoneNumberString = Field(
        default=None,
        max_length=16,
        description="Phone number in E.164 format",
    )
    current_password: PasswordString | None = Field(
        default=None,
        min_length=8,
        max_length=MAX_PASSWORD_BYTES,
        description="Current password for verification",
    )
    new_password: PasswordString | None = Field(
        default=None,
        min_length=8,
        max_length=MAX_PASSWORD_BYTES,
        description="New password (optional)",
    )
    totp_code: str | None = Field(
        default=None,
        min_length=6,
        max_length=6,
        description="Authenticator code, for an email or password change with 2FA on",
    )


class UserResponse(UserBase):
    """Schema for user response (no sensitive data)."""

    id: UUID = Field(description="User ID")
    tenant_id: UUID | None = Field(description="Tenant ID")
    # Read-only. A client cannot turn a second factor on by sending this,
    # that goes through the enrollment endpoints, which require proving a
    # code. It is here because a settings screen has no other way to know
    # which state to draw, and because it must never reach the profile
    # responses other people can read.
    is_2fa_enabled: bool = Field(
        default=False, description="Whether TOTP 2FA is active on this account"
    )
    phone: PhoneNumberString = Field(
        default=None,
        max_length=16,
        description="Phone number in E.164 format",
    )
    # Read-only, changed through `email`. A settings screen shows it until
    # the link mailed to it is opened, and like `phone` it must never reach
    # the profile responses other people can read.
    pending_email: EmailStr | None = Field(
        default=None,
        description="Address an email change is waiting to move to",
    )
    # Read-only. An account made by a social sign in has no password to
    # confirm a change with, so a settings screen offers it a link to set
    # one instead of the email and password forms.
    has_password: bool = Field(
        default=True,
        description="Whether a password can sign this account in",
    )
    created_at: datetime = Field(description="Creation timestamp")
    updated_at: datetime = Field(description="Last update timestamp")


class MeResponse(UserResponse):
    """The signed-in account, with the providers that sign it in."""

    # Only on `/users/me`, because reading them is a query of its own, and
    # a settings screen names the provider on an account with no password.
    sign_in_providers: list[str] = Field(
        description="Linked social sign-in providers, sorted",
    )


class UserListResponse(PaginatedResponse[UserResponse]):
    """Paginated list of users."""


class UserListParameters(PaginationParameters):
    """Query parameters for listing users."""

    is_active: bool | None = Field(default=None, description="Filter by active status")
    # Typed as the enum, not `str`. The endpoint used to do the conversion
    # itself, so an unknown role raised `ValueError` deep in the handler and
    # came back as a 500 rather than a 422.
    role: UserRole | None = Field(default=None, description="Filter by user role")
    search: str | None = Field(default=None, description="Search in email/name")
