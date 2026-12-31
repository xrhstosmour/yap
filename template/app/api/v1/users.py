"""User management API routes.

This module provides user management endpoints for
listing, creating, managing users, and GDPR self-service.
"""

from __future__ import annotations

import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter
from fastapi import HTTPException
from fastapi import Query
from fastapi import status
from fastapi.requests import Request
from fastapi.responses import Response

from app.api.reauthentication import ProofDependency
from app.api.reauthentication import require_reauthentication
from app.core.logging import get_logger
from app.core.pagination import PAGINATION_HEADERS_SPEC
from app.core.pagination import PaginatedResponse
from app.dependencies import AuthTimeDependency
from app.dependencies import CurrentUser
from app.dependencies import SessionDependency
from app.dependencies import SuperuserUser
from app.models.user import User
from app.repositories.oauth_account_repository import OAuthAccountRepository
from app.schemas.user import MeResponse
from app.schemas.user import UserCreate
from app.schemas.user import UserListParameters
from app.schemas.user import UserListResponse
from app.schemas.user import UserResponse
from app.schemas.user import UserUpdate
from app.schemas.user import UserUpdateMe
from app.services.user_service import EmailTakenError
from app.services.user_service import UserService
from app.services.user_service import UserServiceError

router = APIRouter(prefix="/users", tags=["Users"])
logger = get_logger("api.users")


@router.get(
    "",
    response_model=UserListResponse,
    responses=PAGINATION_HEADERS_SPEC,  # type: ignore[arg-type]
    summary="List users",
    description="List all users with pagination and filtering. Admin only.",
)
async def list_users(
    parameters: Annotated[UserListParameters, Query()],
    current_user: SuperuserUser,
    session: SessionDependency,
    request: Request,
) -> PaginatedResponse:
    """List all users (admin only).

    Returns paginated list of users with optional filtering
    by active status, admin status, or search query.
    """
    service = UserService(session)

    users, total = await service.list_users(
        skip=parameters.skip,
        limit=parameters.limit,
        is_active=parameters.is_active,
        role=parameters.role,
        search=parameters.search,
    )

    page = (parameters.skip // parameters.limit) + 1 if parameters.limit > 0 else 1
    pages = (
        (total + parameters.limit - 1) // parameters.limit
        if parameters.limit > 0
        else 1
    )

    return PaginatedResponse(
        content=UserListResponse(
            data=[UserResponse.model_validate(u) for u in users],
            total=total,
            page=page,
            page_size=parameters.limit,
            pages=pages,
        ).model_dump(),
        total=total,
        skip=parameters.skip,
        limit=parameters.limit,
        request=request,
    )


async def _me_response(session: SessionDependency, user: User) -> MeResponse:
    """The account as its owner reads it, with its sign-in providers."""
    accounts = await OAuthAccountRepository(session).get_user_accounts(user.id)
    return MeResponse.model_validate(
        {
            **UserResponse.model_validate(user).model_dump(),
            "sign_in_providers": sorted({str(a.provider) for a in accounts}),
        }
    )


@router.get(
    "/me",
    response_model=MeResponse,
    summary="Get current user",
    description="Get information about the currently authenticated user.",
)
async def get_me(current_user: CurrentUser, session: SessionDependency) -> MeResponse:
    """Get current user profile."""
    return await _me_response(session, current_user)


@router.patch(
    "/me",
    response_model=MeResponse,
    summary="Update current user",
    description=(
        "Update the currently authenticated user's profile. Changing the email "
        "or the password needs `current_password` when the account has one and "
        "`totp_code` when 2FA is on. An account with neither changes its email "
        "after a sign in less than ten minutes old."
    ),
)
async def update_me(
    data: UserUpdateMe,
    current_user: CurrentUser,
    session: SessionDependency,
    auth_time: AuthTimeDependency,
) -> MeResponse:
    """Update current user's profile.

    An email or password change goes through the same step-up check as
    deleting the account, asking for the password as well when 2FA is on.
    The address decides where a password reset goes and a new password
    signs every session out, so with 2FA on, a session and the password
    alone must not be enough for either.
    """
    email_changing = data.email is not None and data.email != current_user.email
    # One check covers both changes, a second would find the code used.
    if email_changing or data.new_password is not None:
        await require_reauthentication(
            session,
            current_user,
            data.current_password,
            data.totp_code,
            auth_time,
            with_password=True,
        )
    service = UserService(session)
    try:
        user = await service.update_profile(current_user, data)
    except EmailTakenError as e:
        # A code, because a client answers a taken address differently from
        # every other 400 this route sends.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "EMAIL_TAKEN", "message": str(e)},
        ) from e
    except UserServiceError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    return await _me_response(session, user)


@router.delete(
    "/me",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete own account",
    description=(
        "Permanently delete the authenticated user's account (GDPR Article 17). "
        "Needs fresh proof in the JSON body, the authenticator code when 2FA "
        "is on, else the password, else a sign in less than ten minutes old."
    ),
)
async def delete_me(
    current_user: CurrentUser,
    session: SessionDependency,
    auth_time: AuthTimeDependency,
    proof: ProofDependency,
) -> None:
    """Self-service account deletion (right to erasure).

    Soft-deletes the account and immediately invalidates all
    outstanding JWTs by bumping `token_version`. The action is
    irreversible from the user's perspective and is logged for
    compliance.
    """
    await require_reauthentication(
        session, current_user, proof.password, proof.totp_code, auth_time
    )
    service = UserService(session)
    await service.delete_me(current_user)


@router.get(
    "/me/export",
    summary="Export personal data",
    description="Download all personal data held for the account (GDPR Article 20).",
)
async def export_my_data(
    current_user: CurrentUser,
    session: SessionDependency,
) -> Response:
    """Personal data export (right to data portability).

    Returns a JSON attachment containing the user's profile, API key
    metadata (no secrets), and audit activity. The export is logged
    for compliance.
    """
    service = UserService(session)
    data = await service.export_my_data(current_user)
    return Response(
        content=json.dumps(data, default=str),
        media_type="application/json",
        headers={
            "Content-Disposition": 'attachment; filename="my-data.json"',
            "Cache-Control": "no-store, private",
            "Pragma": "no-cache",
        },
    )


@router.get(
    "/{user_id}",
    response_model=UserResponse,
    summary="Get user",
    description="Get a specific user by ID. Admin only.",
)
async def get_user(
    user_id: UUID,
    current_user: SuperuserUser,
    session: SessionDependency,
) -> UserResponse:
    """Get user by ID (admin only)."""
    service = UserService(session)
    user = await service.get_by_id(user_id)

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    return UserResponse.model_validate(user)


@router.post(
    "",
    response_model=UserResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Create user",
    description="Create a new user. Admin only.",
)
async def create_user(
    data: UserCreate,
    current_user: SuperuserUser,
    session: SessionDependency,
) -> UserResponse:
    """Create a new user (admin only)."""
    service = UserService(session)

    try:
        user = await service.create(
            data,
            created_by=current_user.id,
            creator_tenant_id=current_user.tenant_id,
        )
        return UserResponse.model_validate(user)
    except (ValueError, UserServiceError) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


@router.patch(
    "/{user_id}",
    response_model=UserResponse,
    summary="Update user",
    description="Update a user. Admin only.",
)
async def update_user(
    user_id: UUID,
    data: UserUpdate,
    current_user: SuperuserUser,
    session: SessionDependency,
) -> UserResponse:
    """Update a user (admin only)."""
    service = UserService(session)
    try:
        user = await service.update(user_id, data, updated_by=current_user.id)
    except UserServiceError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e

    if not user:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )

    return UserResponse.model_validate(user)


@router.delete(
    "/{user_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete user",
    description="Delete a user. Admin only.",
)
async def delete_user(
    user_id: UUID,
    current_user: SuperuserUser,
    session: SessionDependency,
) -> None:
    """Delete a user (admin only)."""
    service = UserService(session)
    deleted = await service.delete(user_id, deleted_by=current_user.id)

    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )


@router.post(
    "/{user_id}/revoke-sessions",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Revoke all user sessions",
    description=(
        "Increment token version for a user, invalidating all active JWT "
        "sessions immediately. Admin only."
    ),
)
async def revoke_user_sessions(
    user_id: UUID,
    current_user: SuperuserUser,
    session: SessionDependency,
) -> None:
    """Revoke all sessions for a user (admin only)."""
    service = UserService(session)
    revoked = await service.revoke_all_sessions(user_id, current_user)

    if not revoked:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="User not found",
        )
