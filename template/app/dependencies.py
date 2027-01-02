"""FastAPI dependencies for dependency injection.

This module provides reusable dependencies for authentication,
database sessions, and common operations.
"""

from __future__ import annotations

from typing import TYPE_CHECKING
from typing import Annotated
from typing import NoReturn
from uuid import UUID

from fastapi import Depends
from fastapi import HTTPException
from fastapi import Query
from fastapi import Request
from fastapi import WebSocket
from fastapi import WebSocketException
from fastapi import status
from fastapi.security import OAuth2PasswordBearer
from jwt import ExpiredSignatureError
from jwt import InvalidTokenError
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core import SYSTEM_TENANT_ID
from app.core.logging import get_logger
from app.core.rate_limit import check_api_key_rate_limit
from app.core.rate_limit import check_user_rate_limit
from app.core.second_factor import lacks_required_second_factor
from app.core.security import decode_token
from app.core.security import is_token_blacklisted
from app.core.tenant import set_current_tenant_id
from app.core.tenant import system_context
from app.core.ws_ticket import consume_ws_ticket
from app.database import get_async_session
from app.database import session_scope
from app.models.api_key import APIKey
from app.models.user import User
from app.models.user import UserRole
from app.repositories.user_repository import UserRepository
from app.services.api_key_service import APIKeyService

if TYPE_CHECKING:
    from app.models.tenant import Tenant

logger = get_logger("deps")

# OAuth2 scheme for JWT Bearer tokens.
# The description is what the docs page shows in its Authorize dialog, which
# otherwise asks for a client ID and secret that this API never reads.
oauth2_scheme = OAuth2PasswordBearer(
    tokenUrl="/api/v1/auth/login",
    description=(
        "Sign in with your email as the username, and your password. "
        "Leave `client_id` and `client_secret` empty, they are not used."
    ),
)

# Type aliases for dependency injection.
# `scope="function"` ends the session (commit + close) before the response is
# sent to the client. The default `scope="request"` defers that to after the
# response is sent, which lets a client that immediately issues a follow-up
# request race ahead of the commit, see issue #86.
SessionDependency = Annotated[
    AsyncSession, Depends(get_async_session, scope="function")
]
AccessTokenDependency = Annotated[str, Depends(oauth2_scheme)]


def is_tenant_usable(tenant: Tenant | None) -> bool:
    """Report whether a tenant may still serve requests.

    Deactivating or soft-deleting a tenant is how an organization is
    offboarded, but that revokes nothing already issued to its members.
    Without this check every access token stayed good until it expired
    and every API key stayed good forever, so a suspended or deleted
    organization kept full read/write access to its own data.

    A tenant of ``None`` is not a deactivated one: users with no tenant
    (OAuth signups, see ``auth_service.py``) fall back to
    ``SYSTEM_TENANT_ID``, which has no row to inspect.

    Args:
        tenant: The tenant to check, or None when the user has none

    Returns:
        True if the tenant is active and not soft-deleted
    """
    if tenant is None:
        return True
    return tenant.is_active and tenant.deleted_at is None


def _bad_token(detail: str) -> HTTPException:
    """Build the 401 for a token that no longer names a live session.

    Never a 403: a client renews its access token on a 401, so any other
    status for an expired one leaves every request failing until the person
    signs in again.

    Args:
        detail: What is wrong with the token.

    Returns:
        The exception to raise.
    """
    return HTTPException(
        status_code=status.HTTP_401_UNAUTHORIZED,
        detail=detail,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def get_current_user(
    session: SessionDependency,
    token: AccessTokenDependency,
    request: Request,
) -> User:
    """Get the current authenticated user from JWT token.

    Extracts and validates the JWT token, using embedded claims
    for tenant context before performing a single DB lookup.

    Args:
        session: Database session
        token: JWT access token
        request: FastAPI request object

    Returns:
        Authenticated User

    Raises:
        HTTPException: 401 when the token is no longer good, 403 when it is
            good and the account or its tenant is switched off.
    """
    try:
        payload = decode_token(token)

        if payload.get("type") != "access":
            raise _bad_token("Invalid token type")

        user_id = payload.get("sub")
        if not user_id:
            raise _bad_token("Invalid token")

        token_identifier = payload.get("jti")
        if isinstance(token_identifier, str) and await is_token_blacklisted(
            token_identifier
        ):
            raise _bad_token("Could not validate credentials")

    except (InvalidTokenError, ExpiredSignatureError) as e:
        raise _bad_token("Could not validate credentials") from e

    user_repository = UserRepository(session)
    # Bootstrapping identity from a signed token's user ID: the tenant isn't
    # known yet, that's what this lookup exists to establish.
    with system_context():
        user = await user_repository.get(UUID(user_id))

    if not user:
        raise _bad_token("User not found")

    if not user.is_active:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="User account is inactive",
        )

    if not is_tenant_usable(user.tenant):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Tenant account is inactive",
        )

    # Reject access tokens issued before the last password change or reset.
    token_version = payload.get("token_version")
    if token_version is not None and int(token_version) != user.token_version:
        raise _bad_token("Could not validate credentials")

    # A user with no tenant (e.g. an OAuth signup, see auth_service.py) still
    # needs a real tenant context, or every tenant-scoped query for the rest
    # of this request would have none either. Falls back to the same
    # well-known system tenant already used for their audit log entries.
    tenant_id = user.tenant_id or SYSTEM_TENANT_ID
    set_current_tenant_id(tenant_id)
    request.state.tenant_id = tenant_id

    request.state.user_id = user.id
    request.state.user = user

    await check_user_rate_limit(str(user.id))

    return user


CurrentUser = Annotated[User, Depends(get_current_user)]


async def get_auth_time(token: AccessTokenDependency) -> int | None:
    """Read when the person last signed in from the access token.

    Args:
        token: JWT access token.

    Returns:
        The `auth_time` claim in epoch seconds, `None` when the token has
        none or cannot be decoded. `CurrentUser` rejects a bad token
        itself, this only reads the claim.
    """
    try:
        value = decode_token(token).get("auth_time")
    except (InvalidTokenError, ExpiredSignatureError):
        return None
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


AuthTimeDependency = Annotated[int | None, Depends(get_auth_time)]


SECOND_FACTOR_REQUIRED = "Turn on two-factor authentication for this account."


async def get_current_superuser(current_user: CurrentUser) -> User:
    """Get the current user if they are a superuser.

    Args:
        current_user: Current authenticated user

    Returns:
        User if superuser

    Raises:
        HTTPException: If user is not a superuser, or is one without 2FA
            outside `local`
    """
    if current_user.role != UserRole.SUPERUSER:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not enough permissions",
        )
    if lacks_required_second_factor(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=SECOND_FACTOR_REQUIRED,
        )
    return current_user


SuperuserUser = Annotated[User, Depends(get_current_superuser)]


def is_platform_admin(user: User) -> bool:
    """Whether a user may act on the whole deployment rather than a tenant.

    A `SUPERUSER` is scoped to their own tenant. Only one whose own
    `tenant_id` is exactly `SYSTEM_TENANT_ID` administers the platform:
    deployment-wide feature flags, metrics and the `/admin` surface. A
    `None` `tenant_id` is deliberately not coalesced, so it reads as "not a
    platform admin" rather than being promoted to the system tenant.
    """
    return user.role == UserRole.SUPERUSER and user.tenant_id == SYSTEM_TENANT_ID


def is_usable_platform_admin(user: User) -> bool:
    """Whether a user may still hold a platform admin WebSocket.

    The one rule for both the handshake and the later re-checks: the account
    is active, still a platform admin, and its tenant is usable.
    """
    return user.is_active and is_platform_admin(user) and is_tenant_usable(user.tenant)


async def get_platform_admin(current_user: SuperuserUser) -> User:
    """Get the current user if they administer the whole platform.

    Raises:
        HTTPException: If the superuser belongs to any tenant but the system one.
    """
    if not is_platform_admin(current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Not enough permissions",
        )
    return current_user


PlatformAdminUser = Annotated[User, Depends(get_platform_admin)]


async def load_user_for_websocket(user_id: UUID) -> User | None:
    """Look a user up on a session of its own, closed before this returns.

    A WebSocket handler holds the socket for minutes. Depending on
    `SessionDependency` would hold a pool connection for all of them, so
    the lookup opens a short session instead, and loads the tenant while
    it is open, which is what the callers read afterwards.

    Args:
        user_id: The user to load.

    Returns:
        The user with its tenant loaded, or `None` if there is no such user.
    """
    async with session_scope() as session:
        # Bootstrapping identity from a ticket's user ID: the tenant isn't
        # known yet, that's what this lookup exists to establish.
        with system_context():
            user = await UserRepository(session).get(user_id)
        if user is not None:
            # Read now, the session is closed once this block ends.
            _ = user.tenant
    return user


async def _refuse_websocket(websocket: WebSocket, reason: str) -> NoReturn:
    """Accept the handshake, then end it with a 1008 close.

    A `WebSocketException` raised before `accept` is answered by uvicorn with
    an HTTP 403 and the close code is lost. Accepting first lets the client
    see the 1008 and the reason. The raised exception is turned into the
    close frame by the framework, so the close is sent exactly once.

    Args:
        websocket: The incoming, not yet accepted, connection
        reason: Why the connection is refused

    Raises:
        WebSocketException: Always, with the policy-violation code
    """
    await websocket.accept()
    raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason=reason)


async def get_current_user_ws(
    websocket: WebSocket,
    ticket: Annotated[str | None, Query()] = None,
) -> User:
    """Authenticate a WebSocket connection from a single-use ticket.

    WebSocket handshakes have no equivalent of the ``Authorization`` header
    dependency used by ``get_current_user``, and passing the JWT itself as a
    ``?token=`` query parameter would leak it into server/proxy access logs.
    Instead the client first mints a short-lived, single-use ticket via
    ``POST /auth/ws-ticket`` (see ``app.core.ws_ticket``) and passes that as
    ``ticket`` here. Failures go through `_refuse_websocket`, so the client
    sees a real 1008 close.

    The user is read on a short session of its own, see
    `load_user_for_websocket`, so no pool connection is held while the
    socket is open.

    Args:
        websocket: The incoming, not yet accepted, connection
        ticket: Single-use ticket minted by ``POST /auth/ws-ticket``

    Returns:
        Authenticated User

    Raises:
        WebSocketException: If the ticket is missing, invalid/expired, or
            the user cannot be validated
    """
    if not ticket:
        await _refuse_websocket(websocket, "Missing authentication ticket")

    claim = await consume_ws_ticket(ticket)
    if not claim:
        await _refuse_websocket(websocket, "Invalid or expired ticket")

    user = await load_user_for_websocket(UUID(claim.user_id))

    if not user:
        await _refuse_websocket(websocket, "User not found")

    if user.token_version != claim.token_version:
        await _refuse_websocket(websocket, "Session revoked")

    if not user.is_active:
        await _refuse_websocket(websocket, "User account is inactive")

    if not is_tenant_usable(user.tenant):
        await _refuse_websocket(websocket, "Tenant account is inactive")

    # See get_current_user() for why this falls back rather than skipping.
    set_current_tenant_id(user.tenant_id or SYSTEM_TENANT_ID)

    return user


CurrentUserWS = Annotated[User, Depends(get_current_user_ws)]


async def get_current_superuser_ws(
    websocket: WebSocket, current_user: CurrentUserWS
) -> User:
    """Get the current WebSocket user if they are a superuser.

    Args:
        websocket: The incoming, not yet accepted, connection
        current_user: Current authenticated WebSocket user

    Returns:
        User if superuser

    Raises:
        WebSocketException: If user is not a superuser
    """
    if current_user.role != UserRole.SUPERUSER:
        await _refuse_websocket(websocket, "Not enough permissions")
    if lacks_required_second_factor(current_user):
        await _refuse_websocket(websocket, SECOND_FACTOR_REQUIRED)
    return current_user


SuperuserUserWS = Annotated[User, Depends(get_current_superuser_ws)]


async def get_platform_admin_ws(
    websocket: WebSocket, current_user: SuperuserUserWS
) -> User:
    """Get the current WebSocket user if they administer the whole platform.

    See `is_usable_platform_admin`.

    Args:
        websocket: The incoming, not yet accepted, connection
        current_user: Current authenticated superuser WebSocket user
    """
    if not is_usable_platform_admin(current_user):
        await _refuse_websocket(websocket, "Not enough permissions")
    return current_user


PlatformAdminUserWS = Annotated[User, Depends(get_platform_admin_ws)]


async def get_api_key_auth(
    session: SessionDependency,
    request: Request,
) -> APIKey | None:
    """Authenticate request using API key.

    Checks for X-API-Key header and validates the key.
    If valid, sets the tenant context and checks rate limits.

    Args:
        session: Database session
        request: FastAPI request object

    Returns:
        APIKey if valid, None otherwise
    """
    api_key_header = request.headers.get("X-API-Key")

    if not api_key_header:
        return None

    # Parse key (format: key_id:key_secret).
    if ":" not in api_key_header:
        return None

    key_id, key_secret = api_key_header.split(":", 1)

    # Verified through the service, not the repository. The repository's
    # own verify_key ran bcrypt synchronously, freezing the event loop for
    # every other request for the duration of the hash, returned early when
    # no row matched so response time told an attacker which key IDs exist,
    # and never stamped `last_used_at`, leaving usage tracking always NULL.
    service = APIKeyService(session)
    api_key = await service.verify(key_id, key_secret)

    if not api_key or not is_tenant_usable(api_key.tenant):
        return None

    # Set tenant context.
    set_current_tenant_id(api_key.tenant_id)
    request.state.tenant_id = api_key.tenant_id
    request.state.api_key = api_key

    # Check rate limit.
    await check_api_key_rate_limit(api_key.key_id)

    return api_key


APIKeyAuth = Annotated[APIKey | None, Depends(get_api_key_auth)]


async def get_optional_current_user(
    session: SessionDependency,
    request: Request,
) -> User | None:
    """Try to authenticate via JWT Bearer token, returning None on failure.

    Unlike get_current_user, this does not raise HTTPException on missing
    or invalid auth, making it suitable for endpoints that accept multiple
    auth methods.

    Args:
        session: Database session
        request: FastAPI request object

    Returns:
        Authenticated User or None
    """
    authorization = request.headers.get("Authorization")
    if not authorization or not authorization.startswith("Bearer "):
        return None

    token = authorization[len("Bearer ") :]

    try:
        payload = decode_token(token)

        if payload.get("type") != "access":
            return None

        user_id = payload.get("sub")
        if not user_id:
            return None

        token_identifier = payload.get("jti")
        if isinstance(token_identifier, str) and await is_token_blacklisted(
            token_identifier
        ):
            return None

    except (InvalidTokenError, ExpiredSignatureError):
        return None

    user_repository = UserRepository(session)
    # Bootstrapping identity from a signed token's user ID: the tenant isn't
    # known yet, that's what this lookup exists to establish.
    with system_context():
        user = await user_repository.get(UUID(user_id))

    if not user or not user.is_active or not is_tenant_usable(user.tenant):
        return None

    # Reject access tokens issued before the last password change or reset.
    token_version = payload.get("token_version")
    if token_version is not None and int(token_version) != user.token_version:
        return None

    # See get_current_user() for why this falls back rather than skipping.
    tenant_id = user.tenant_id or SYSTEM_TENANT_ID
    set_current_tenant_id(tenant_id)
    request.state.tenant_id = tenant_id

    request.state.user_id = user.id
    request.state.user = user

    await check_user_rate_limit(str(user.id))

    return user


OptionalCurrentUser = Annotated[User | None, Depends(get_optional_current_user)]


async def get_any_auth(
    current_user: OptionalCurrentUser,
    api_key: APIKeyAuth,
) -> User | APIKey | None:
    """Get either user or API key authentication.

    Tries both JWT and API key authentication. Returns the first valid
    credential found, or None if neither is present.

    Returns:
        User, APIKey, or None based on what was provided
    """
    return current_user or api_key


AnyAuth = Annotated[User | APIKey | None, Depends(get_any_auth)]
