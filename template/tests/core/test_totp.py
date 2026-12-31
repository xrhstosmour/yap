"""Unit tests for TOTP helpers in `app.core.security`."""

from __future__ import annotations

from base64 import b32decode
from base64 import b32encode
from datetime import UTC
from datetime import datetime
from datetime import timedelta
from unittest.mock import MagicMock
from unittest.mock import patch

import pytest

from app.core import security
from app.core.security import build_totp_provisioning_uri
from app.core.security import generate_recovery_codes
from app.core.security import generate_totp_code
from app.core.security import generate_totp_secret
from app.core.security import verify_totp
from app.core.settings import settings

# The secret of the RFC 6238 Appendix B examples.
RFC_SECRET = b32encode(b"12345678901234567890").decode("ascii")

# Ten seconds into a 30-second step, so a step either side is a whole
# step away and never on a boundary.
NOW = datetime(2026, 5, 1, 12, 0, 10, tzinfo=UTC)


class TestGenerateTotpSecret:
    """Tests for generate_totp_secret()."""

    def test_returns_base32_string(self) -> None:
        """Secret should be a non-empty string."""
        secret = generate_totp_secret()
        assert isinstance(secret, str)
        assert len(secret) > 0

    def test_secrets_are_unique(self) -> None:
        """Each call should return a different secret."""
        assert generate_totp_secret() != generate_totp_secret()

    def test_secret_is_160_bits_of_unpadded_base32(self) -> None:
        """Secret should decode, with no padding, to the 20 bytes RFC 4226 asks for."""
        assert len(b32decode(generate_totp_secret())) == 20


class TestGenerateTotpCode:
    """Tests for generate_totp_code()."""

    @pytest.mark.parametrize(
        ("timestamp", "code"),
        [
            (59, "287082"),
            (1111111109, "081804"),
            (1111111111, "050471"),
            (1234567890, "005924"),
            (2000000000, "279037"),
            (20000000000, "353130"),
        ],
    )
    def test_matches_the_rfc_examples(self, timestamp: int, code: str) -> None:
        """The six digits an authenticator app shows for the RFC 6238 examples."""
        moment = datetime.fromtimestamp(timestamp, UTC)
        assert generate_totp_code(RFC_SECRET, moment) == code


class TestBuildTotpProvisioningUri:
    """Tests for build_totp_provisioning_uri()."""

    def test_returns_otpauth_uri(self) -> None:
        """URI should start with otpauth://."""
        secret = generate_totp_secret()
        uri = build_totp_provisioning_uri("test@example.com", secret)
        assert uri.startswith("otpauth://totp/")

    def test_uri_contains_email(self) -> None:
        """URI should embed the user's email."""
        secret = generate_totp_secret()
        uri = build_totp_provisioning_uri("alice@example.com", secret)
        assert "alice" in uri

    def test_uri_contains_secret(self) -> None:
        """URI should contain the secret parameter."""
        secret = generate_totp_secret()
        uri = build_totp_provisioning_uri("test@example.com", secret)
        assert f"secret={secret}" in uri

    def test_percent_encodes_the_issuer_and_the_account(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Spaces become `%20`, never `+`, which some apps show as written."""
        monkeypatch.setattr(settings, "PRODUCT_NAME", "Example App")
        uri = build_totp_provisioning_uri("a+b@example.com", RFC_SECRET)
        assert uri == (
            "otpauth://totp/Example%20App:a%2Bb%40example.com"
            f"?secret={RFC_SECRET}&issuer=Example%20App"
        )


class TestVerifyTotp:
    """Tests for verify_totp()."""

    def test_valid_code_returns_true(self) -> None:
        """A freshly generated code should verify."""
        secret = generate_totp_secret()
        code = generate_totp_code(secret)
        assert verify_totp(secret, code) is True

    @pytest.mark.parametrize(
        ("drift", "accepted"),
        [(-60, False), (-30, True), (0, True), (30, True), (60, False)],
    )
    def test_allows_one_step_of_clock_drift(
        self, monkeypatch: pytest.MonkeyPatch, drift: int, accepted: bool
    ) -> None:
        """A phone 30 seconds off still signs in, one a minute off does not."""
        code = generate_totp_code(RFC_SECRET, NOW + timedelta(seconds=drift))
        clock = MagicMock(wraps=datetime)
        clock.now.return_value = NOW
        monkeypatch.setattr(security, "datetime", clock)
        assert verify_totp(RFC_SECRET, code) is accepted

    @pytest.mark.parametrize(
        "code", ["", "12345", "1234567", "12345a", " 12345", "١٢٣٤٥٦"]
    )
    def test_refuses_anything_but_six_digits(self, code: str) -> None:
        """Short, long, lettered or non-Latin codes are refused, never an error."""
        assert verify_totp(RFC_SECRET, code) is False

    def test_accepts_full_width_digits(self) -> None:
        """Digits from a full-width keyboard count as the digits they show."""
        secret = generate_totp_secret()
        code = generate_totp_code(secret)
        full_width = "".join(chr(0xFF10 + int(digit)) for digit in code)
        assert verify_totp(secret, full_width) is True

    def test_invalid_code_returns_false(self) -> None:
        """A wrong code should not verify."""
        secret = generate_totp_secret()
        assert verify_totp(secret, "000000") is False

    def test_wrong_secret_returns_false(self) -> None:
        """A code for a different secret should not verify."""
        secret1 = generate_totp_secret()
        secret2 = generate_totp_secret()
        code = generate_totp_code(secret1)
        assert verify_totp(secret2, code) is False


class TestGenerateRecoveryCodes:
    """Tests for generate_recovery_codes()."""

    def test_returns_ten_codes_by_default(self) -> None:
        """Should return 10 codes by default."""
        codes = generate_recovery_codes()
        assert len(codes) == settings.TOTP_RECOVERY_CODE_COUNT

    def test_custom_count(self) -> None:
        """Should return the requested number of codes."""
        codes = generate_recovery_codes(5)
        assert len(codes) == 5

    def test_code_format_is_xxxx_xxxx(self) -> None:
        """Each code should be in XXXX-XXXX format."""
        for code in generate_recovery_codes():
            parts = code.split("-")
            assert len(parts) == 2
            assert len(parts[0]) == 4
            assert len(parts[1]) == 4

    def test_retries_on_collision(self) -> None:
        """A colliding draw must be discarded and retried, not kept.

        Forces `secrets.choice` to draw the same 8 characters twice in a
        row (a collision under the 36^8 keyspace, astronomically unlikely
        in practice but not impossible) before a third, different draw.
        Without a dedup-and-retry loop, the second draw would silently
        produce a duplicate code instead of a fresh one.
        """
        with patch(
            "app.core.security.secrets.choice",
            side_effect=list("AAAAAAAA") + list("AAAAAAAA") + list("BBBBBBBB"),
        ):
            codes = generate_recovery_codes(2)

        assert set(codes) == {"AAAA-AAAA", "BBBB-BBBB"}

    def test_codes_are_unique(self) -> None:
        """All codes in a batch should be unique."""
        codes = generate_recovery_codes(10)
        assert len(set(codes)) == 10
