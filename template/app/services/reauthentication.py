"""Step-up authentication for actions a stolen session must not perform.

An access token proves a sign in happened, not that the owner is at the
keyboard now. Enrolling a second factor, registering a passkey or deleting
the account hands a token holder a lasting hold on the account, so those
ask for something fresh first.
"""

from __future__ import annotations

import time
from typing import Literal

from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.security import is_password_usable
from app.models.user import User
from app.services.two_factor_service import InvalidProofPasswordError
from app.services.two_factor_service import InvalidTOTPError
from app.services.two_factor_service import TwoFactorAuthService

#: How recent a sign in must be to count as proof for an account that has
#: neither a second factor nor a password to ask for.
REAUTH_WINDOW_SECONDS = 600


#: Which proof failed: the password, the authenticator code, or a sign in
#: too old to count for an account with neither.
RefusalReason = Literal["password", "code", "sign_in"]


class ReauthenticationRequiredError(Exception):
    """The proof offered is missing, wrong or too old.

    `reason` names the proof that failed, so a client can mark the field to
    fix without matching the English message.
    """

    def __init__(self, message: str, reason: RefusalReason) -> None:
        super().__init__(message)
        self.reason: RefusalReason = reason


async def require_fresh_proof(
    session: AsyncSession,
    user: User,
    password: str | None,
    totp_code: str | None,
    auth_time: int | None,
    *,
    with_password: bool = False,
) -> None:
    """Demand fresh proof that the owner is behind the session.

    The strongest factor the account has decides what counts: a TOTP code
    when 2FA is on, else the password, else a sign in less than
    `REAUTH_WINDOW_SECONDS` old, read from the token's `auth_time` claim.
    Refreshing a session keeps `auth_time` as it was, so it never extends
    the window. Accounts made before the claim existed carry none and sign
    in again.

    `with_password` asks a 2FA account for its password as well as the
    code, for a change that knowing the password must also guard.

    Args:
        session: Database session.
        user: The signed-in user.
        password: Password sent with the request, if any.
        totp_code: Authenticator code sent with the request, if any.
        auth_time: `auth_time` claim of the access token, if it has one.
        with_password: Also ask a 2FA account for its password, when it has
            a usable one.

    Raises:
        ReauthenticationRequiredError: If the proof is missing, wrong or old.
        TwoFactorRateLimitError: If too many proofs were tried recently.
        TwoFactorError: If the account's TOTP secret cannot be read.
    """
    two_factor = TwoFactorAuthService(session)
    has_password = is_password_usable(user.hashed_password)

    # The password goes first, on an attempt counter of its own, so a wrong
    # one is refused before it can spend an authenticator code.
    if has_password and (with_password or not user.is_2fa_enabled):
        if not password:
            raise ReauthenticationRequiredError(
                "The account password is required.", "password"
            )
        try:
            await two_factor.verify_proof_password(user, password)
        except InvalidProofPasswordError as error:
            raise ReauthenticationRequiredError(str(error), "password") from error

    if user.is_2fa_enabled:
        if not totp_code:
            raise ReauthenticationRequiredError(
                "An authenticator code is required.", "code"
            )
        try:
            await two_factor.verify_proof_code(user, totp_code)
        except InvalidTOTPError as error:
            raise ReauthenticationRequiredError(str(error), "code") from error
    elif not has_password:
        require_recent_sign_in(auth_time)


def require_recent_sign_in(auth_time: int | None) -> None:
    """Refuse a session signed in more than `REAUTH_WINDOW_SECONDS` ago.

    The proof left to an account with no password: a sign in it just made,
    which passed its second factor when it has one.

    Args:
        auth_time: `auth_time` claim of the access token, if it has one.

    Raises:
        ReauthenticationRequiredError: If the sign in is too old or unknown.
    """
    if auth_time is None or time.time() - auth_time > REAUTH_WINDOW_SECONDS:
        raise ReauthenticationRequiredError("Sign in again to continue.", "sign_in")
