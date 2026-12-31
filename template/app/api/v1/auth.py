"""Authentication API routes.

This module provides authentication endpoints including
login, registration, token refresh, email verification,
password reset, Google OAuth and Sign in with Apple.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter
from fastapi import Depends
from fastapi import HTTPException
from fastapi import Query
from fastapi import Request
from fastapi import status
from fastapi.security import OAuth2PasswordRequestForm
from jwt import ExpiredSignatureError
from jwt import InvalidTokenError

from app.api.reauthentication import ProofDependency
from app.api.reauthentication import reauthentication_refused
from app.api.reauthentication import require_reauthentication
from app.core.logging import get_logger
from app.core.rate_limit import RateLimitExceeded
from app.core.rate_limit import check_auth_rate_limit
from app.core.security import decode_token
from app.core.security import verify_email_verification_token
from app.core.ws_ticket import WS_TICKET_TTL_SECONDS
from app.core.ws_ticket import create_ws_ticket
from app.dependencies import AccessTokenDependency
from app.dependencies import AuthTimeDependency
from app.dependencies import CurrentUser
from app.dependencies import SessionDependency
from app.schemas.auth import AppleAuthUrlResponse
from app.schemas.auth import AppleCallbackRequest
from app.schemas.auth import AppleNativeLoginRequest
from app.schemas.auth import GoogleAuthUrlResponse
from app.schemas.auth import GoogleCallbackRequest
from app.schemas.auth import LoginResponse
from app.schemas.auth import LogoutRequest
from app.schemas.auth import MagicLinkRequest
from app.schemas.auth import MagicLinkVerifyRequest
from app.schemas.auth import PasswordChangeRequest
from app.schemas.auth import PasswordResetConfirmRequest
from app.schemas.auth import PasswordResetRequest
from app.schemas.auth import RecoveryCodesRenewRequest
from app.schemas.auth import RecoveryCodesResponse
from app.schemas.auth import RefreshTokenRequest
from app.schemas.auth import RegisterRequest
from app.schemas.auth import TokenResponse
from app.schemas.auth import TwoFactorConfirmRequest
from app.schemas.auth import TwoFactorDisableRequest
from app.schemas.auth import TwoFactorEnrollmentConfirmRequest
from app.schemas.auth import TwoFactorEnrollResponse
from app.schemas.auth import TwoFactorStatusResponse
from app.schemas.auth import TwoFactorVerifyRequest
from app.schemas.auth import TwoFactorVerifyResponse
from app.schemas.auth import WebAuthnLoginBeginRequest
from app.schemas.auth import WebAuthnLoginBeginResponse
from app.schemas.auth import WebAuthnLoginCompleteRequest
from app.schemas.auth import WebAuthnRegisterBeginResponse
from app.schemas.auth import WebAuthnRegisterCompleteRequest
from app.schemas.auth import WebAuthnRegisterCompleteResponse
from app.schemas.auth import WSTicketResponse
from app.schemas.user import UserResponse
from app.services.auth_service import AuthenticationError
from app.services.auth_service import AuthService
from app.services.auth_service import EmailAlreadyExistsError
from app.services.auth_service import InvalidCredentialsError
from app.services.auth_service import LoginThrottledError
from app.services.auth_service import MinimumAgeNotConfirmedError
from app.services.auth_service import OAuthProviderUnavailableError
from app.services.auth_service import UserInactiveError
from app.services.auth_service import UsernameAlreadyExistsError

router = APIRouter(prefix="/auth", tags=["Authentication"])
logger = get_logger("api.auth")

INVALID_VERIFICATION_TOKEN = "Invalid or expired verification token."


@router.post(
    "/register",
    response_model=TokenResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Register a new user",
    description="Create a new user account and return access tokens.",
    dependencies=[Depends(check_auth_rate_limit)],
)
async def register(
    data: RegisterRequest,
    session: SessionDependency,
) -> TokenResponse:
    """Register a new user account.

    Creates a new user with the provided credentials
    and returns JWT tokens for immediate authentication.
    """
    service = AuthService(session)

    try:
        user = await service.register(data)
        return service.create_tokens(user)
    except EmailAlreadyExistsError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except UsernameAlreadyExistsError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e
    except MinimumAgeNotConfirmedError as e:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail=str(e),
        ) from e


@router.post(
    "/login",
    response_model=LoginResponse,
    summary="Login",
    description=(
        "Authenticate with email and password. "
        "Returns tokens directly, or a 2FA challenge if the account has 2FA enabled."
    ),
    dependencies=[Depends(check_auth_rate_limit)],
)
async def login(
    request: Request,
    form_data: Annotated[OAuth2PasswordRequestForm, Depends()],
    session: SessionDependency,
) -> LoginResponse:
    """Authenticate user and return tokens or a 2FA challenge."""
    service = AuthService(session)

    try:
        user = await service.authenticate(
            form_data.username,
            form_data.password,
            client_host=request.client.host if request.client else None,
        )
    except LoginThrottledError as e:
        raise RateLimitExceeded(e.retry_after) from e
    except InvalidCredentialsError as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(e),
            headers={"WWW-Authenticate": "Bearer"},
        ) from e
    except UserInactiveError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        ) from e

    return await service.issue_login_response(user)


@router.get(
    "/2fa/status",
    response_model=TwoFactorStatusResponse,
    summary="2FA status",
    description=(
        "Whether 2FA is on, since when, and how many recovery codes are left, "
        "for a security settings screen."
    ),
)
async def two_factor_status(
    current_user: CurrentUser,
    session: SessionDependency,
) -> TwoFactorStatusResponse:
    """Report the current user's second factor and recovery codes."""
    from app.services.two_factor_service import TwoFactorAuthService

    if not current_user.is_2fa_enabled:
        return TwoFactorStatusResponse(is_enabled=False)
    service = TwoFactorAuthService(session)
    return TwoFactorStatusResponse(
        is_enabled=True,
        enabled_at=current_user.totp_confirmed_at,
        recovery_codes_remaining=await service.unused_recovery_code_count(
            current_user.id
        ),
        recovery_codes_total=await service.recovery_code_count(current_user.id),
    )


@router.post(
    "/2fa/enroll",
    response_model=TwoFactorEnrollResponse,
    status_code=status.HTTP_200_OK,
    summary="Begin 2FA enrollment",
    description=(
        "Generate a TOTP secret and QR code. Needs fresh proof, the account "
        "password, or a sign in less than ten minutes old when it has none. "
        "Call POST /auth/2fa/confirm with a valid code to activate 2FA."
    ),
)
async def enroll_2fa(
    current_user: CurrentUser,
    session: SessionDependency,
    auth_time: AuthTimeDependency,
    proof: ProofDependency,
) -> TwoFactorEnrollResponse:
    """Begin TOTP 2FA enrollment for the current user.

    Returns a QR code data URL and plaintext recovery codes.
    Recovery codes are shown only once, store them securely.
    """
    from app.services.two_factor_service import TwoFactorAlreadyEnabledError
    from app.services.two_factor_service import TwoFactorAuthService

    await require_reauthentication(
        session, current_user, proof.password, proof.totp_code, auth_time
    )
    service = TwoFactorAuthService(session)
    try:
        secret, qr_data_url, recovery_codes = await service.begin_enrollment(
            current_user
        )
    except TwoFactorAlreadyEnabledError as e:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(e),
        ) from e
    return TwoFactorEnrollResponse(
        qr_data_url=qr_data_url,
        secret=secret,
        recovery_codes=recovery_codes,
    )


@router.post(
    "/2fa/confirm",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Confirm 2FA enrollment",
    description=(
        "Verify the first TOTP code to activate 2FA on the account. Needs "
        "fresh proof as well, the account password, or a sign in less than "
        "ten minutes old when it has none."
    ),
)
async def confirm_2fa(
    data: TwoFactorEnrollmentConfirmRequest,
    current_user: CurrentUser,
    session: SessionDependency,
    auth_time: AuthTimeDependency,
) -> None:
    """Confirm TOTP enrollment by verifying the first valid code."""
    from app.services.two_factor_service import InvalidTOTPError
    from app.services.two_factor_service import TwoFactorAlreadyEnabledError
    from app.services.two_factor_service import TwoFactorAuthService
    from app.services.two_factor_service import TwoFactorError
    from app.services.two_factor_service import TwoFactorRateLimitError

    await require_reauthentication(
        session, current_user, data.password, None, auth_time
    )
    service = TwoFactorAuthService(session)
    try:
        await service.confirm_enrollment(current_user, data.totp_code)
    except TwoFactorRateLimitError as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(e),
            headers={"Retry-After": "300"},
        ) from e
    except (InvalidTOTPError, TwoFactorError, TwoFactorAlreadyEnabledError) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


@router.post(
    "/2fa/verify",
    response_model=TwoFactorVerifyResponse,
    summary="Complete 2FA login",
    description=(
        "Exchange a 2FA challenge token + TOTP code (or recovery code) "
        "for full JWT tokens. Signing in with a recovery code also says how "
        "many unused codes are left."
    ),
)
async def verify_2fa(
    data: TwoFactorVerifyRequest,
    session: SessionDependency,
) -> TwoFactorVerifyResponse:
    """Complete 2FA login by verifying the challenge + TOTP or recovery code."""
    from app.services.two_factor_service import InvalidTOTPError
    from app.services.two_factor_service import TwoFactorAuthService
    from app.services.two_factor_service import TwoFactorError
    from app.services.two_factor_service import TwoFactorRateLimitError

    if not data.totp_code and not data.recovery_code:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="Either totp_code or recovery_code is required.",
        )

    service = TwoFactorAuthService(session)
    auth_service = AuthService(session)

    try:
        if data.totp_code:
            user = await service.verify_challenge(data.challenge_token, data.totp_code)
        else:
            user = await service.verify_challenge_with_recovery(
                data.challenge_token,
                data.recovery_code,  # type: ignore[arg-type]
            )
    except TwoFactorRateLimitError as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(e),
            headers={"Retry-After": "300"},
        ) from e
    except (InvalidTOTPError, TwoFactorError) as e:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=str(e),
        ) from e

    tokens = auth_service.create_tokens(user)
    remaining = (
        None if data.totp_code else await service.unused_recovery_code_count(user.id)
    )
    return TwoFactorVerifyResponse(
        **tokens.model_dump(), recovery_codes_remaining=remaining
    )


@router.delete(
    "/2fa/disable",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Disable 2FA",
    description="Disable TOTP 2FA. Requires a valid TOTP code to confirm.",
)
async def disable_2fa(
    data: TwoFactorDisableRequest,
    current_user: CurrentUser,
    session: SessionDependency,
) -> None:
    """Disable TOTP 2FA for the current user."""
    from app.services.two_factor_service import InvalidTOTPError
    from app.services.two_factor_service import TwoFactorAuthService
    from app.services.two_factor_service import TwoFactorError
    from app.services.two_factor_service import TwoFactorNotEnabledError
    from app.services.two_factor_service import TwoFactorRateLimitError

    service = TwoFactorAuthService(session)
    try:
        await service.disable(current_user, data.totp_code)
    except TwoFactorNotEnabledError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except TwoFactorRateLimitError as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(e),
            headers={"Retry-After": "300"},
        ) from e
    except InvalidTOTPError as e:
        # A code, because a client asks for a wrong code again under its
        # field, and a secret it cannot read is not something retyping fixes.
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"code": "CODE_WRONG", "message": str(e)},
        ) from e
    except TwoFactorError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


@router.post(
    "/2fa/recovery-codes",
    response_model=RecoveryCodesResponse,
    summary="Regenerate recovery codes",
    description="Regenerate all recovery codes. Requires a valid TOTP code.",
)
async def regenerate_recovery_codes(
    data: TwoFactorConfirmRequest,
    current_user: CurrentUser,
    session: SessionDependency,
) -> RecoveryCodesResponse:
    """Regenerate all 2FA recovery codes for the current user."""
    from app.services.two_factor_service import InvalidTOTPError
    from app.services.two_factor_service import TwoFactorAuthService
    from app.services.two_factor_service import TwoFactorError
    from app.services.two_factor_service import TwoFactorNotEnabledError
    from app.services.two_factor_service import TwoFactorRateLimitError

    service = TwoFactorAuthService(session)
    try:
        new_codes = await service.regenerate_recovery_codes(
            current_user, data.totp_code
        )
    except TwoFactorNotEnabledError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    except TwoFactorRateLimitError as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(e),
            headers={"Retry-After": "300"},
        ) from e
    except (InvalidTOTPError, TwoFactorError) as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    return RecoveryCodesResponse(recovery_codes=new_codes)


@router.post(
    "/2fa/recovery-codes/renew",
    response_model=RecoveryCodesResponse,
    summary="Start renewing recovery codes",
    description=(
        "Mint a new set of recovery codes with the account password, or, for "
        "an account with no password, a sign in under ten minutes old. The old "
        "set keeps working until POST /auth/2fa/recovery-codes/renew/confirm."
    ),
)
async def renew_recovery_codes(
    data: RecoveryCodesRenewRequest,
    current_user: CurrentUser,
    session: SessionDependency,
    auth_time: AuthTimeDependency,
) -> RecoveryCodesResponse:
    """Mint new recovery codes, pending until the user confirms them."""
    from app.services.reauthentication import ReauthenticationRequiredError
    from app.services.two_factor_service import TwoFactorAuthService
    from app.services.two_factor_service import TwoFactorError
    from app.services.two_factor_service import TwoFactorRateLimitError

    service = TwoFactorAuthService(session)
    try:
        new_codes = await service.begin_recovery_code_renewal(
            current_user, data.password, auth_time
        )
    except ReauthenticationRequiredError as e:
        raise reauthentication_refused(e) from e
    except TwoFactorRateLimitError as e:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail=str(e),
            headers={"Retry-After": "300"},
        ) from e
    except TwoFactorError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e
    return RecoveryCodesResponse(recovery_codes=new_codes)


@router.post(
    "/2fa/recovery-codes/renew/confirm",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Confirm renewed recovery codes",
    description="Put the renewed recovery codes in force and retire the old set.",
)
async def confirm_renewed_recovery_codes(
    current_user: CurrentUser,
    session: SessionDependency,
) -> None:
    """Swap the pending recovery codes in once the user has saved them."""
    from app.services.two_factor_service import TwoFactorAuthService
    from app.services.two_factor_service import TwoFactorError

    try:
        await TwoFactorAuthService(session).confirm_recovery_code_renewal(current_user)
    except TwoFactorError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


@router.post(
    "/refresh",
    response_model=TokenResponse,
    summary="Refresh token",
    description="Exchange a refresh token for new access tokens.",
)
async def refresh_token(
    data: RefreshTokenRequest,
    session: SessionDependency,
) -> TokenResponse:
    """Refresh access token using refresh token.

    Validates the refresh token and returns new access/refresh
    token pair. The old refresh token is invalidated.
    """
    service = AuthService(session)

    try:
        return await service.refresh_tokens(data.refresh_token)
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid refresh token",
        ) from exc


@router.post(
    "/logout",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Logout",
    description="Invalidate current access token and optional refresh token.",
)
async def logout(
    data: LogoutRequest,
    current_user: CurrentUser,
    access_token: AccessTokenDependency,
    session: SessionDependency,
) -> None:
    """Logout current user by blacklisting token identifiers."""
    try:
        payload = decode_token(access_token)
    except (InvalidTokenError, ExpiredSignatureError) as error:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid access token",
        ) from error

    service = AuthService(session)
    try:
        await service.logout(
            user=current_user,
            access_payload=payload,
            refresh_token=data.refresh_token,
        )
    except AuthenticationError as error:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(error),
        ) from error


@router.post(
    "/change-password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Change password",
    description=(
        "Change the current user's password. Needs `current_password`, and "
        "`totp_code` as well when 2FA is on."
    ),
)
async def change_password(
    data: PasswordChangeRequest,
    current_user: CurrentUser,
    session: SessionDependency,
    auth_time: AuthTimeDependency,
) -> None:
    """Change the current user's password.

    A new password signs every session out, the owner's included, so with
    2FA on, a session and the password alone must not be enough to set
    it. The password is checked before the code, so a wrong one spends
    no code.
    """
    await require_reauthentication(
        session,
        current_user,
        data.current_password,
        data.totp_code,
        auth_time,
        with_password=True,
    )
    service = AuthService(session)

    try:
        await service.change_password(
            current_user,
            data.current_password,
            data.new_password,
        )
    except InvalidCredentialsError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(e),
        ) from e


@router.get(
    "/me",
    response_model=UserResponse,
    summary="Get current user",
    description="Get information about the currently authenticated user.",
)
async def get_me(current_user: CurrentUser) -> UserResponse:
    """Get current authenticated user.

    Returns the authenticated user's profile without sensitive fields
    such as hashed_password.
    """
    return UserResponse.model_validate(current_user)


@router.post(
    "/ws-ticket",
    response_model=WSTicketResponse,
    summary="Mint a WebSocket auth ticket",
    description=(
        "Issue a short-lived, single-use ticket for authenticating a "
        "WebSocket connection. WebSocket handshakes cannot carry an "
        "Authorization header, so this avoids passing the JWT itself as a "
        "URL query parameter."
    ),
)
async def create_websocket_ticket(current_user: CurrentUser) -> WSTicketResponse:
    """Mint a WebSocket auth ticket for the current user.

    Pass the returned ticket as the `ticket` query parameter when opening
    a `/ws/*` connection. Expires in `WS_TICKET_TTL_SECONDS` if unused.
    """
    ticket = await create_ws_ticket(str(current_user.id), current_user.token_version)
    return WSTicketResponse(ticket=ticket, expires_in=WS_TICKET_TTL_SECONDS)


@router.post(
    "/send-verification-email",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Send verification email",
    description="Send an email verification link to the current user's address.",
)
async def send_verification_email(
    current_user: CurrentUser,
    session: SessionDependency,
) -> None:
    """Send an email verification link to the authenticated user.

    Generates a single-use token and dispatches a Celery task to
    deliver the verification email. With an email change waiting, the
    link goes to the new address, so a verified account can still ask.
    Returns 400 if already verified with nothing waiting.
    """
    if current_user.is_verified and current_user.pending_email is None:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Email address is already verified.",
        )

    service = AuthService(session)
    await service.send_verification_email(current_user)


@router.get(
    "/verify-email",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Verify email address",
    description="Verify email address using the token from the verification email.",
)
async def verify_email(
    session: SessionDependency,
    token: Annotated[
        str | None,
        Query(description="Verification token from email"),
    ] = None,
) -> None:
    """Verify a user's email address.

    Validates the single-use token and marks the user as verified.
    Returns 400 if the token is missing, expired, or already used.
    """
    if not token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=INVALID_VERIFICATION_TOKEN,
        )

    verified_token = await verify_email_verification_token(token)

    if not verified_token:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=INVALID_VERIFICATION_TOKEN,
        )

    user_id, email_hash = verified_token
    service = AuthService(session)
    try:
        await service.verify_user(user_id, email_hash)
    except AuthenticationError as e:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=INVALID_VERIFICATION_TOKEN,
        ) from e


@router.post(
    "/forgot-password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Request password reset",
    description="Send a password reset link to the given email address.",
    dependencies=[Depends(check_auth_rate_limit)],
)
async def forgot_password(
    data: PasswordResetRequest,
    session: SessionDependency,
) -> None:
    """Send a password reset email.

    Always returns 204 regardless of whether the address is registered,
    to prevent user enumeration. The reset link expires in 1 hour.
    """
    service = AuthService(session)
    await service.send_password_reset_email(data.email)


@router.post(
    "/reset-password",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Confirm password reset",
    description=(
        "Reset password using the token from the reset email. Passkeys and "
        "API keys are revoked, an enrolled second factor is kept and still "
        "required at the next login."
    ),
)
async def reset_password(
    data: PasswordResetConfirmRequest,
    session: SessionDependency,
) -> None:
    """Reset a user's password using a valid reset token.

    Consumes the single-use token and updates the password. All
    outstanding JWTs are invalidated by bumping `token_version`, and the
    account's passkeys and API keys are revoked. TOTP and recovery codes are
    kept. Returns 400 if the token is missing, expired, or already used.
    """
    service = AuthService(session)
    try:
        await service.reset_password(data.token, data.new_password)
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.get(
    "/google",
    response_model=GoogleAuthUrlResponse,
    summary="Initiate Google OAuth",
    description="Get the Google OAuth 2.0 authorization URL to start the login flow.",
    dependencies=[Depends(check_auth_rate_limit)],
)
async def google_auth(
    session: SessionDependency,
    redirect_uri: Annotated[
        str, Query(description="URI Google should redirect to after consent")
    ],
) -> GoogleAuthUrlResponse:
    """Get the Google OAuth 2.0 authorization URL.

    Generates a single-use CSRF state token backed by Redis and
    constructs the Google consent-screen URL. The caller must
    redirect the end-user to the returned URL.
    Returns 503 if Google OAuth credentials are not configured.
    """
    service = AuthService(session)
    try:
        url = await service.get_google_auth_url(redirect_uri)
        return GoogleAuthUrlResponse(url=url)
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail=str(exc),
        ) from exc


@router.post(
    "/webauthn/register/begin",
    response_model=WebAuthnRegisterBeginResponse,
    summary="Begin WebAuthn registration",
    description=(
        "Generate WebAuthn registration options for passkey creation. Needs "
        "fresh proof, the authenticator code when 2FA is on, else the "
        "password, else a sign in less than ten minutes old. Completing the "
        "registration needs the challenge issued here, so it takes none."
    ),
)
async def webauthn_register_begin(
    current_user: CurrentUser,
    session: SessionDependency,
    auth_time: AuthTimeDependency,
    proof: ProofDependency,
) -> WebAuthnRegisterBeginResponse:
    """Begin WebAuthn passkey registration.

    Returns the options dict that the frontend passes to
    ``navigator.credentials.create()``.
    """
    from app.services.webauthn_service import WebAuthnService

    await require_reauthentication(
        session, current_user, proof.password, proof.totp_code, auth_time
    )
    service = WebAuthnService(session)
    options = await service.begin_registration(current_user)
    return WebAuthnRegisterBeginResponse(options=options)


@router.post(
    "/webauthn/register/complete",
    response_model=WebAuthnRegisterCompleteResponse,
    summary="Complete WebAuthn registration",
    description="Verify and store a WebAuthn credential after attestation.",
)
async def webauthn_register_complete(
    data: WebAuthnRegisterCompleteRequest,
    current_user: CurrentUser,
    session: SessionDependency,
) -> WebAuthnRegisterCompleteResponse:
    """Complete WebAuthn passkey registration.

    Verifies the attestation and stores the credential for future
    passwordless logins.
    """
    from app.services.webauthn_service import WebAuthnError
    from app.services.webauthn_service import WebAuthnService

    service = WebAuthnService(session)
    try:
        cred = await service.complete_registration(
            current_user, data.credential, data.device_name or "Passkey"
        )
    except WebAuthnError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    return WebAuthnRegisterCompleteResponse(
        credential_id=cred.credential_id,
        device_name=cred.device_name,
    )


@router.post(
    "/webauthn/login/begin",
    response_model=WebAuthnLoginBeginResponse,
    summary="Begin WebAuthn login",
    description="Generate WebAuthn authentication options for passkey login.",
    dependencies=[Depends(check_auth_rate_limit)],
)
async def webauthn_login_begin(
    session: SessionDependency,
    data: WebAuthnLoginBeginRequest | None = None,
) -> WebAuthnLoginBeginResponse:
    """Begin WebAuthn passkey login.

    Returns the options dict that the frontend passes to
    ``navigator.credentials.get()``.
    """
    from app.services.webauthn_service import WebAuthnService

    service = WebAuthnService(session)
    email = data.email if data else None
    options, challenge_session_key = await service.begin_authentication(email=email)
    return WebAuthnLoginBeginResponse(
        options=options, challenge_session_key=challenge_session_key
    )


@router.post(
    "/webauthn/login/complete",
    response_model=LoginResponse,
    summary="Complete WebAuthn login",
    description="Verify a WebAuthn assertion and return access tokens.",
    dependencies=[Depends(check_auth_rate_limit)],
)
async def webauthn_login_complete(
    data: WebAuthnLoginCompleteRequest,
    session: SessionDependency,
) -> LoginResponse:
    """Complete WebAuthn passkey login.

    Verifies the assertion signature and issues JWT tokens for the
    authenticated user, or a 2FA challenge if the account also has
    TOTP 2FA enabled.
    """
    from app.services.webauthn_service import WebAuthnError
    from app.services.webauthn_service import WebAuthnService

    service = WebAuthnService(session)
    try:
        user = await service.complete_authentication(
            data.credential, challenge_session_key=data.challenge_session_key
        )
    except WebAuthnError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    auth_service = AuthService(session)
    return await auth_service.issue_login_response(user)


@router.post(
    "/magic-link",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Request magic link",
    description="Send a passwordless login link to the given email address.",
    dependencies=[Depends(check_auth_rate_limit)],
)
async def request_magic_link(
    data: MagicLinkRequest,
    session: SessionDependency,
) -> None:
    """Send a passwordless login link.

    Always returns 204 regardless of whether the address is registered,
    to prevent user enumeration. The login link expires in 15 minutes.
    """
    service = AuthService(session)
    await service.send_magic_link(data.email)


@router.post(
    "/magic-link/verify",
    response_model=LoginResponse,
    summary="Verify magic link",
    description="Exchange a magic link token for access tokens, or a 2FA challenge.",
)
async def verify_magic_link(
    data: MagicLinkVerifyRequest,
    session: SessionDependency,
) -> LoginResponse:
    """Verify a magic link token and return JWT tokens.

    Consumes the single-use token and issues a token pair, or a 2FA
    challenge if the account has 2FA enabled.
    Returns 400 if the token is invalid or expired.
    """
    service = AuthService(session)
    try:
        return await service.verify_magic_link(data.token)
    except (AuthenticationError, UserInactiveError) as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


@router.post(
    "/google/callback",
    response_model=LoginResponse,
    summary="Google OAuth callback",
    description="Exchange a Google authorization code for YAP access tokens.",
    dependencies=[Depends(check_auth_rate_limit)],
)
async def google_callback(
    data: GoogleCallbackRequest,
    session: SessionDependency,
) -> LoginResponse:
    """Complete the Google OAuth login flow.

    Validates the CSRF state, exchanges the authorization code for a
    Google access token, fetches the user profile, then finds or
    creates a local account. Returns YAP JWT tokens on success, or a
    2FA challenge if the linked account has 2FA enabled.
    Returns 400 if the state is invalid or the code exchange fails.
    Returns 403 if the account is inactive.

    The redirect_uri is validated against the value stored in Redis
    during /google initiation (see auth_service.google_login), which
    prevents open-redirect attacks via parameter manipulation.
    """
    service = AuthService(session)
    try:
        return await service.google_login(data.code, data.state, data.redirect_uri)
    except UserInactiveError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(exc),
        ) from exc
    except AuthenticationError as exc:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc


def _apple_login_error(exc: AuthenticationError) -> HTTPException:
    """Map an Apple sign-in failure to its HTTP status."""
    if isinstance(exc, OAuthProviderUnavailableError):
        status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    elif isinstance(exc, UserInactiveError):
        status_code = status.HTTP_403_FORBIDDEN
    else:
        status_code = status.HTTP_400_BAD_REQUEST
    return HTTPException(status_code=status_code, detail=str(exc))


@router.post(
    "/apple/native",
    response_model=LoginResponse,
    summary="Native Sign in with Apple",
    description="Exchange an identity token from the iOS system sheet for tokens.",
    dependencies=[Depends(check_auth_rate_limit)],
)
async def apple_native_login(
    data: AppleNativeLoginRequest,
    session: SessionDependency,
) -> LoginResponse:
    """Sign in with the identity token an app got from Apple.

    Returns 400 if the token does not verify, 403 if the account is
    inactive, and 503 if `APPLE_BUNDLE_ID` is unset or Apple's keys
    cannot be fetched.
    """
    service = AuthService(session)
    try:
        return await service.apple_native_login(
            data.identity_token,
            data.nonce,
            data.full_name,
            authorization_code=data.authorization_code,
        )
    except AuthenticationError as exc:
        raise _apple_login_error(exc) from exc


@router.get(
    "/apple",
    response_model=AppleAuthUrlResponse,
    summary="Initiate Sign in with Apple",
    description="Get the Apple authorization URL to start the web flow.",
    dependencies=[Depends(check_auth_rate_limit)],
)
async def apple_auth(
    session: SessionDependency,
    redirect_uri: Annotated[
        str, Query(description="URI Apple should post the result to")
    ],
) -> AppleAuthUrlResponse:
    """Get the Sign in with Apple authorization URL.

    Returns 503 if the web flow is not configured.
    """
    service = AuthService(session)
    try:
        return AppleAuthUrlResponse(url=await service.get_apple_auth_url(redirect_uri))
    except AuthenticationError as exc:
        raise _apple_login_error(exc) from exc


@router.post(
    "/apple/callback",
    response_model=LoginResponse,
    summary="Sign in with Apple callback",
    description="Exchange an Apple authorization code for tokens.",
    dependencies=[Depends(check_auth_rate_limit)],
)
async def apple_callback(
    data: AppleCallbackRequest,
    session: SessionDependency,
) -> LoginResponse:
    """Complete the Apple web flow.

    Returns 400 if the state, code or token is invalid, 403 if the
    account is inactive, and 503 if the web flow is not configured or
    Apple cannot be reached.
    """
    service = AuthService(session)
    try:
        return await service.apple_login(
            data.code, data.state, data.redirect_uri, data.full_name
        )
    except AuthenticationError as exc:
        raise _apple_login_error(exc) from exc
