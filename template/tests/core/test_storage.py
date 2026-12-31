"""Unit tests for StorageService helpers."""

from __future__ import annotations

import io
from collections.abc import Generator
from unittest.mock import ANY
from unittest.mock import MagicMock
from unittest.mock import patch
from uuid import UUID

import PIL.Image
import pytest
from botocore.exceptions import ClientError
from botocore.signers import generate_presigned_url as boto_generate_presigned_url

from app.core import SYSTEM_TENANT_ID
from app.core.storage import _build_thumbnail
from app.core.storage import _ensure_bucket
from app.core.storage import _s3_client
from app.core.storage import build_object_key
from app.core.storage import delete_object
from app.core.storage import download_object
from app.core.storage import get_download_url
from app.core.storage import is_thumbnailable
from app.core.storage import strip_image_metadata
from app.core.storage import upload_file
from app.core.storage import upload_object
from app.core.tenant import tenant_context

# Object keys name the uploader, so every call needs one.
UPLOADER = UUID("00000000-0000-0000-0000-0000000000b1")


def _client_error(code: str, operation_name: str = "HeadBucket") -> ClientError:
    """Build a botocore ClientError with the given error code."""
    return ClientError({"Error": {"Code": code, "Message": code}}, operation_name)


@pytest.fixture(autouse=True)
def mock_s3_client() -> MagicMock:
    """Mock boto3 S3 client for all tests."""
    with patch("app.core.storage._s3_client") as mock:
        client = MagicMock()
        client.head_bucket = MagicMock()
        client.create_bucket = MagicMock()
        client.put_object = MagicMock()
        # Specced against the real signer rather than a bare MagicMock,
        # which accepts any keyword and so silently passed a call boto3
        # itself rejects. `Parameters=` instead of `Params=` lived here
        # undetected exactly that way. The function is attached to the
        # client at runtime rather than declared on its class, so the
        # spec comes from `botocore.signers`.
        client.generate_presigned_url = MagicMock(
            spec=boto_generate_presigned_url,
            return_value="https://presigned.url/test",
        )
        mock.return_value = client
        yield client


class TestUploadFile:
    """Tests for upload_file()."""

    @pytest.mark.asyncio
    async def test_uploads_content_and_returns_key(
        self, mock_s3_client: MagicMock
    ) -> None:
        """Should upload content and return object key with hash."""
        content = b"hello world"
        object_key, content_hash = await upload_file(
            content=content,
            mimetype="text/plain",
            uploaded_by=UPLOADER,
        )

        assert (
            content_hash
            == "b94d27b9934d3e08a52e52d7da7dabfac484efe37a5380ee9088f7ace2efcde9"
        )
        assert "uploads/" in object_key
        mock_s3_client.put_object.assert_called_once_with(
            Bucket=ANY, Key=ANY, Body=content, ContentType="text/plain"
        )

    @pytest.mark.asyncio
    async def test_creates_bucket_if_missing(self, mock_s3_client: MagicMock) -> None:
        """Should create bucket on first upload."""
        mock_s3_client.head_bucket.side_effect = _client_error("404")

        await upload_file(content=b"test", mimetype="text/plain", uploaded_by=UPLOADER)

        mock_s3_client.create_bucket.assert_called_once()


class TestObjectKeyNamespacing:
    """Object keys must name both the tenant and the uploader.

    Deduplication is per uploader (see the `File` model docstring), so
    every distinct uploader of identical bytes owns a row with its own
    reference count. On a shared key, the first of them to reach zero
    purges the object out from under the rest, whose downloads then 404.
    """

    FIRST_TENANT = UUID("00000000-0000-0000-0000-0000000000a1")
    SECOND_TENANT = UUID("00000000-0000-0000-0000-0000000000a2")
    FIRST_UPLOADER = UUID("00000000-0000-0000-0000-0000000000b1")
    SECOND_UPLOADER = UUID("00000000-0000-0000-0000-0000000000b2")

    @pytest.mark.asyncio
    async def test_identical_content_gets_a_key_per_tenant(self) -> None:
        """Two tenants uploading the same bytes get two distinct objects."""
        content = b"content uploaded by two tenants"

        with tenant_context(self.FIRST_TENANT):
            first_key, first_hash = await upload_file(
                content=content,
                mimetype="text/plain",
                uploaded_by=self.FIRST_UPLOADER,
            )
        with tenant_context(self.SECOND_TENANT):
            second_key, second_hash = await upload_file(
                content=content,
                mimetype="text/plain",
                uploaded_by=self.FIRST_UPLOADER,
            )

        assert first_hash == second_hash
        assert first_key != second_key
        assert (
            first_key
            == f"uploads/{self.FIRST_TENANT}/{self.FIRST_UPLOADER}/{first_hash}"
        )
        assert (
            second_key
            == f"uploads/{self.SECOND_TENANT}/{self.FIRST_UPLOADER}/{second_hash}"
        )

    @pytest.mark.asyncio
    async def test_identical_content_gets_a_key_per_uploader(self) -> None:
        """Two colleagues uploading the same bytes get two distinct objects."""
        content = b"content uploaded by two colleagues"

        with tenant_context(self.FIRST_TENANT):
            first_key, first_hash = await upload_file(
                content=content,
                mimetype="text/plain",
                uploaded_by=self.FIRST_UPLOADER,
            )
            second_key, second_hash = await upload_file(
                content=content,
                mimetype="text/plain",
                uploaded_by=self.SECOND_UPLOADER,
            )

        assert first_hash == second_hash
        assert first_key != second_key

    def test_falls_back_to_the_system_tenant_without_context(self) -> None:
        """No tenant context keys under `SYSTEM_TENANT_ID`, as rows do."""
        with tenant_context(None):
            key = build_object_key("uploads", "abc123", self.FIRST_UPLOADER)

        assert key == f"uploads/{SYSTEM_TENANT_ID}/{self.FIRST_UPLOADER}/abc123"

    def test_explicit_tenant_wins_over_the_context(self) -> None:
        """A passed tenant is used even when a different one is in context."""
        with tenant_context(self.FIRST_TENANT):
            key = build_object_key(
                "thumbnails", "abc123", self.FIRST_UPLOADER, self.SECOND_TENANT
            )

        assert key == f"thumbnails/{self.SECOND_TENANT}/{self.FIRST_UPLOADER}/abc123"


class _MemoryCache:
    """Stands in for Redis, which unit tests deliberately do not have.

    Only the two calls the signer makes, so the test is about whether the
    URL is reused rather than about the cache implementation.
    """

    def __init__(self) -> None:
        self.entries: dict[str, str] = {}

    async def get(self, key: str) -> str | None:
        return self.entries.get(key)

    async def set(self, key: str, value: object, ttl: int | None = None) -> bool:
        self.entries[key] = str(value)
        return True


@pytest.fixture
def presigned_url_cache() -> Generator[_MemoryCache]:
    """Give the signer somewhere to remember a URL between calls."""
    cache = _MemoryCache()

    async def _get_cache() -> _MemoryCache:
        return cache

    with patch("app.core.cache.get_cache", _get_cache):
        yield cache


class TestGetDownloadUrl:
    """Tests for get_download_url()."""

    @pytest.mark.asyncio
    async def test_the_same_object_is_signed_once(
        self, mock_s3_client: MagicMock, presigned_url_cache: _MemoryCache
    ) -> None:
        """Two reads of one object have to hand out the same address.

        The signature covers a timestamp, so signing twice produces two
        URLs for the same bytes, and a client that caches images by URL
        downloads them again every time a response embeds them.
        """
        first = await get_download_url(object_key="stable-key")
        second = await get_download_url(object_key="stable-key")

        assert first == second
        assert mock_s3_client.generate_presigned_url.call_count == 1

    @pytest.mark.asyncio
    async def test_a_different_disposition_is_a_different_url(
        self, mock_s3_client: MagicMock, presigned_url_cache: _MemoryCache
    ) -> None:
        """Or a browser would download a photo instead of showing it."""
        await get_download_url(object_key="shared-key", mimetype="image/png")
        await get_download_url(
            object_key="shared-key", mimetype="text/html", filename="page.html"
        )

        assert mock_s3_client.generate_presigned_url.call_count == 2

    @pytest.mark.asyncio
    async def test_returns_presigned_url(self, mock_s3_client) -> None:
        """Should return a presigned URL."""
        url = await get_download_url(object_key="test-key")
        assert url == "https://presigned.url/test"
        mock_s3_client.generate_presigned_url.assert_called_once()

    @pytest.mark.asyncio
    async def test_custom_expiry_passed_to_presigned_url(
        self, mock_s3_client: MagicMock
    ) -> None:
        """Should pass custom expiry time to generate_presigned_url."""
        await get_download_url(object_key="test-key", expires_in=900)

        mock_s3_client.generate_presigned_url.assert_called_once()
        _, kwargs = mock_s3_client.generate_presigned_url.call_args
        assert kwargs.get("ExpiresIn") == 900

    @pytest.mark.asyncio
    async def test_non_image_forces_attachment_disposition(
        self, mock_s3_client: MagicMock
    ) -> None:
        """A non-image mimetype must not render inline in a browser.

        Otherwise an uploaded HTML/SVG file served back under its own
        content type would execute in the viewer's origin.
        """
        await get_download_url(
            object_key="test-key", mimetype="text/html", filename="page.html"
        )

        _, kwargs = mock_s3_client.generate_presigned_url.call_args
        disposition = kwargs["Params"]["ResponseContentDisposition"]
        assert disposition == (
            "attachment; filename=\"page.html\"; filename*=UTF-8''page.html"
        )

    @pytest.mark.asyncio
    async def test_control_characters_never_reach_the_disposition_header(
        self, mock_s3_client: MagicMock
    ) -> None:
        """A CR or LF in a filename must not become a second header line."""
        await get_download_url(
            object_key="test-key",
            mimetype="text/html",
            filename="a\r\nX-Injected: 1\x00.html",
        )

        _, kwargs = mock_s3_client.generate_presigned_url.call_args
        disposition = kwargs["Params"]["ResponseContentDisposition"]
        assert not any(character in disposition for character in "\r\n\x00")
        assert 'filename="aX-Injected: 1.html"' in disposition

    @pytest.mark.asyncio
    async def test_svg_forces_attachment_disposition(
        self, mock_s3_client: MagicMock
    ) -> None:
        """`image/svg+xml` must not render inline either.

        Regression: the original check was `not mimetype.startswith(
        "image/")`, and `image/svg+xml` matches that prefix despite SVG
        being able to embed `<script>` that executes on inline render,
        the exact class of vulnerability this is meant to prevent.
        """
        await get_download_url(
            object_key="test-key", mimetype="image/svg+xml", filename="logo.svg"
        )

        _, kwargs = mock_s3_client.generate_presigned_url.call_args
        assert "attachment" in kwargs["Params"]["ResponseContentDisposition"]

    @pytest.mark.asyncio
    async def test_image_mimetype_does_not_force_attachment(
        self, mock_s3_client: MagicMock
    ) -> None:
        """Images on the inline-safe allowlist may still render inline."""
        await get_download_url(object_key="test-key", mimetype="image/png")

        _, kwargs = mock_s3_client.generate_presigned_url.call_args
        assert "ResponseContentDisposition" not in kwargs["Params"]

    @pytest.mark.asyncio
    async def test_the_verified_mimetype_decides_the_served_type(
        self, mock_s3_client: MagicMock
    ) -> None:
        """The stored object's own type cannot turn an image into HTML."""
        await get_download_url(object_key="test-key", mimetype="image/png")

        _, kwargs = mock_s3_client.generate_presigned_url.call_args
        assert kwargs["Params"]["ResponseContentType"] == "image/png"

    @pytest.mark.asyncio
    async def test_no_mimetype_does_not_force_attachment(
        self, mock_s3_client: MagicMock
    ) -> None:
        """Without a mimetype (e.g. thumbnails), behavior is unchanged."""
        await get_download_url(object_key="test-key")

        _, kwargs = mock_s3_client.generate_presigned_url.call_args
        assert "ResponseContentDisposition" not in kwargs["Params"]

    @pytest.mark.asyncio
    async def test_non_ascii_filename_is_encoded_not_mangled(
        self, mock_s3_client: MagicMock
    ) -> None:
        """A non-ASCII filename must round-trip via `filename*`, not mangle
        the quoted ASCII fallback."""
        await get_download_url(
            object_key="test-key", mimetype="text/plain", filename="résumé.txt"
        )

        _, kwargs = mock_s3_client.generate_presigned_url.call_args
        disposition = kwargs["Params"]["ResponseContentDisposition"]
        assert "filename*=UTF-8''r%C3%A9sum%C3%A9.txt" in disposition


class TestS3Client:
    """Tests for _s3_client()."""

    def test_s3_client_returns_boto3_client(self) -> None:
        """_s3_client returns a boto3 S3 client via session."""
        mock_client = MagicMock()
        mock_session_instance = MagicMock()
        mock_session_instance.client.return_value = mock_client

        # boto3 is imported inside _s3_client(); inject a mock into sys.modules.
        mock_boto3 = MagicMock()
        mock_boto3.Session.return_value = mock_session_instance

        with patch.dict("sys.modules", {"boto3": mock_boto3}):
            result = _s3_client()

        assert result is mock_client
        mock_boto3.Session.assert_called_once()


class TestEnsureBucket:
    """Tests for _ensure_bucket()."""

    @pytest.mark.asyncio
    async def test_ensure_bucket_creates_when_missing(self) -> None:
        """_ensure_bucket calls create_bucket when head_bucket raises 404."""
        mock_client = MagicMock()
        mock_client.head_bucket.side_effect = _client_error("404")

        with patch("app.core.storage._s3_client", return_value=mock_client):
            await _ensure_bucket("test-bucket")

        mock_client.head_bucket.assert_called_once_with(Bucket="test-bucket")
        mock_client.create_bucket.assert_called_once_with(Bucket="test-bucket")

    @pytest.mark.asyncio
    async def test_ensure_bucket_skips_create_when_exists(self) -> None:
        """_ensure_bucket does not call create_bucket when bucket exists."""
        mock_client = MagicMock()
        mock_client.head_bucket.return_value = {}  # No error

        with patch("app.core.storage._s3_client", return_value=mock_client):
            await _ensure_bucket("test-bucket")

        mock_client.head_bucket.assert_called_once_with(Bucket="test-bucket")
        mock_client.create_bucket.assert_not_called()

    @pytest.mark.asyncio
    async def test_ensure_bucket_reraises_non_not_found_error(self) -> None:
        """_ensure_bucket propagates errors other than 'bucket not found'."""
        mock_client = MagicMock()
        mock_client.head_bucket.side_effect = _client_error("403")

        with (
            patch("app.core.storage._s3_client", return_value=mock_client),
            pytest.raises(ClientError),
        ):
            await _ensure_bucket("test-bucket")

        mock_client.head_bucket.assert_called_once_with(Bucket="test-bucket")
        mock_client.create_bucket.assert_not_called()


class TestIsThumbnailable:
    """Tests for is_thumbnailable()."""

    def test_png_is_thumbnailable(self) -> None:
        assert is_thumbnailable("image/png") is True

    def test_jpeg_is_thumbnailable(self) -> None:
        assert is_thumbnailable("image/jpeg") is True

    def test_webp_is_thumbnailable(self) -> None:
        assert is_thumbnailable("image/webp") is True

    @pytest.mark.parametrize("mimetype", ["image/tiff", "image/svg+xml", "image/PNG"])
    def test_other_image_types_are_not_thumbnailable(self, mimetype: str) -> None:
        """Only the types with a pinned decoder reach Pillow at all."""
        assert is_thumbnailable(mimetype) is False

    def test_gif_is_not_thumbnailable(self) -> None:
        """GIFs are excluded from thumbnail generation."""
        assert is_thumbnailable("image/gif") is False

    def test_non_image_is_not_thumbnailable(self) -> None:
        assert is_thumbnailable("text/plain") is False


class TestBuildThumbnail:
    """Tests for _build_thumbnail()."""

    def test_builds_thumbnail_from_image(self) -> None:
        """Should return source dimensions and resized thumbnail bytes."""
        mock_img = MagicMock()
        mock_img.size = (1920, 1080)
        mock_img.copy.return_value = mock_img

        with patch("PIL.Image.open", return_value=mock_img):
            width, height, thumbnail_bytes = _build_thumbnail(
                b"fake-image-data", "image/png"
            )

        assert width == 1920
        assert height == 1080
        assert isinstance(thumbnail_bytes, bytes)
        mock_img.thumbnail.assert_called_once()

    def test_builds_a_webp_thumbnail_for_a_webp(self) -> None:
        """The thumbnail is stored under the source's mimetype, so it has
        to be that format too."""
        output = io.BytesIO()
        PIL.Image.new("RGBA", (1600, 900)).save(output, format="WEBP")

        width, height, thumbnail = _build_thumbnail(output.getvalue(), "image/webp")

        built = PIL.Image.open(io.BytesIO(thumbnail))
        assert (width, height) == (1600, 900)
        assert built.format == "WEBP"
        assert built.size == (800, 450)

    def test_refuses_an_image_type_it_has_no_decoder_for(self) -> None:
        """A row whose type has no pinned decoder never reaches Pillow,
        even when the bytes are a photo Pillow could read."""
        with pytest.raises(PIL.UnidentifiedImageError, match="image/tiff"):
            _build_thumbnail(_photo(), "image/tiff")

    def test_unprocessable_image_raises(self) -> None:
        """Should propagate the decode error for the caller to handle."""
        with (
            patch("PIL.Image.open", side_effect=OSError("cannot identify image")),
            pytest.raises(OSError, match="cannot identify image"),
        ):
            _build_thumbnail(b"not-actually-an-image", "image/png")

    def test_applies_max_image_pixels_guard(self) -> None:
        """PIL's decode-bomb guard is set from `MAX_IMAGE_PIXELS`, not left
        at PIL's own much higher default.

        Set once rather than saved/restored per call: every caller wants
        the same cap, and a per-call save/restore would race under
        concurrent `asyncio.to_thread` calls.
        """
        import PIL.Image

        from app.core.storage import MAX_IMAGE_PIXELS

        observed: dict[str, int | None] = {}

        def fake_open(_data: object, formats: list[str] | None = None) -> MagicMock:
            observed["limit"] = PIL.Image.MAX_IMAGE_PIXELS
            mock_img = MagicMock()
            mock_img.size = (10, 10)
            mock_img.copy.return_value = mock_img
            return mock_img

        with patch("PIL.Image.open", side_effect=fake_open):
            _build_thumbnail(b"fake-image-data", "image/png")

        assert observed["limit"] == MAX_IMAGE_PIXELS
        assert PIL.Image.MAX_IMAGE_PIXELS == MAX_IMAGE_PIXELS

    def test_decompression_bomb_raises_pil_error(self) -> None:
        """A decompression bomb surfaces as `PIL.Image.DecompressionBombError`
        so the caller (the thumbnail task) can handle it explicitly."""
        import PIL.Image

        with (
            patch(
                "PIL.Image.open",
                side_effect=PIL.Image.DecompressionBombError("image too large"),
            ),
            pytest.raises(PIL.Image.DecompressionBombError),
        ):
            _build_thumbnail(b"huge-image-data", "image/png")

    def test_decompression_bomb_warning_band_also_raises(self) -> None:
        """An image between 1x and 2x `MAX_IMAGE_PIXELS` must also be
        rejected, not silently decoded.

        Regression: PIL only raises `DecompressionBombError` above 2x
        `MAX_IMAGE_PIXELS`, between 1x and 2x it only emits
        `DecompressionBombWarning` (via `warnings.warn`) and decodes
        anyway, which would have let an image up to twice the intended
        cap through. `_build_thumbnail` must escalate that warning to an
        exception, not just handle a warning PIL never actually raises
        this way in the test.
        """
        import warnings

        import PIL.Image

        def fake_open(_data: object, formats: list[str] | None = None) -> MagicMock:
            warnings.warn(
                PIL.Image.DecompressionBombWarning("image too large for cache limit"),
                stacklevel=1,
            )
            mock_img = MagicMock()
            mock_img.size = (10, 10)
            mock_img.copy.return_value = mock_img
            return mock_img

        with (
            patch("PIL.Image.open", side_effect=fake_open),
            pytest.raises(PIL.Image.DecompressionBombWarning),
        ):
            _build_thumbnail(b"big-image-data", "image/png")


def _photo(exif: PIL.Image.Exif | None = None, size: tuple[int, int] = (4, 2)) -> bytes:
    """A small JPEG, with the given EXIF written into it."""
    output = io.BytesIO()
    image = PIL.Image.new("RGB", size, "red")
    image.save(output, format="JPEG", exif=exif or PIL.Image.Exif())
    return output.getvalue()


def _located_exif() -> PIL.Image.Exif:
    """EXIF the way a phone writes it: a location and a rotated sensor."""
    exif = PIL.Image.Exif()
    # Orientation 6, the sensor was turned a quarter clockwise.
    exif[0x0112] = 6
    # GPS IFD: north 37 degrees 58 minutes, east 23 degrees 43 minutes.
    exif[0x8825] = {1: "N", 2: (37.0, 58.0, 0.0), 3: "E", 4: (23.0, 43.0, 0.0)}
    return exif


class TestStripImageMetadata:
    """Tests for strip_image_metadata()."""

    def test_drops_the_location_and_keeps_the_photo_upright(self) -> None:
        stripped = PIL.Image.open(
            io.BytesIO(strip_image_metadata(_photo(_located_exif()), "image/jpeg"))
        )

        assert dict(stripped.getexif()) == {}
        assert stripped.size == (2, 4)

    def test_drops_the_location_from_a_webp(self) -> None:
        photo = PIL.Image.open(io.BytesIO(_photo(_located_exif())))
        output = io.BytesIO()
        photo.save(output, format="WEBP", exif=photo.getexif())

        stripped = PIL.Image.open(
            io.BytesIO(strip_image_metadata(output.getvalue(), "image/webp"))
        )

        assert stripped.format == "WEBP"
        assert dict(stripped.getexif()) == {}

    def test_returns_a_photo_without_metadata_untouched(self) -> None:
        photo = _photo()

        assert strip_image_metadata(photo, "image/jpeg") is photo

    def test_refuses_a_photo_declared_as_another_image_type(self) -> None:
        """Each declared type is read with its own decoder only, so a JPEG
        declared as a PNG is refused rather than opened by whichever
        decoder recognises it."""
        with pytest.raises(PIL.UnidentifiedImageError):
            strip_image_metadata(_photo(_located_exif()), "image/png")

    def test_refuses_an_image_type_it_has_no_decoder_for(self) -> None:
        content = b"<svg xmlns='http://www.w3.org/2000/svg'/>"

        with pytest.raises(PIL.UnidentifiedImageError, match="image/svg"):
            strip_image_metadata(content, "image/svg+xml")

    def test_refuses_an_image_whose_metadata_cannot_be_read(self) -> None:
        content = b"\x89PNG\r\n\x1a\n" + b"cut short"

        with pytest.raises(OSError, match="Truncated"):
            strip_image_metadata(content, "image/png")

    def test_refuses_a_located_photo_whose_pixels_are_cut_short(self) -> None:
        photo = _photo(_located_exif(), size=(64, 64))
        truncated = photo[: photo.index(b"\xff\xda") + 16]

        with pytest.raises(OSError, match="truncated"):
            strip_image_metadata(truncated, "image/jpeg")


class TestUploadObject:
    """Tests for upload_object()."""

    @pytest.mark.asyncio
    async def test_uploads_bytes_under_given_key(
        self, mock_s3_client: MagicMock
    ) -> None:
        await upload_object("thumbnails/abc123", b"thumb-bytes", "image/png")

        mock_s3_client.put_object.assert_called_once_with(
            Bucket=ANY,
            Key="thumbnails/abc123",
            Body=b"thumb-bytes",
            ContentType="image/png",
        )

    @pytest.mark.asyncio
    async def test_creates_bucket_if_missing(self, mock_s3_client: MagicMock) -> None:
        mock_s3_client.head_bucket.side_effect = _client_error("404")

        await upload_object("key", b"data", "text/plain")

        mock_s3_client.create_bucket.assert_called_once()


class TestDownloadObject:
    """Tests for download_object()."""

    @pytest.mark.asyncio
    async def test_returns_object_bytes(self, mock_s3_client: MagicMock) -> None:
        mock_body = MagicMock()
        mock_body.read.return_value = b"original-bytes"
        mock_s3_client.get_object.return_value = {"Body": mock_body}

        content = await download_object("uploads/abc123")

        assert content == b"original-bytes"
        mock_s3_client.get_object.assert_called_once_with(
            Bucket=ANY, Key="uploads/abc123"
        )


class TestDeleteObject:
    """Tests for delete_object()."""

    @pytest.mark.asyncio
    async def test_delete_object_idempotent_when_already_gone(
        self, mock_s3_client: MagicMock
    ) -> None:
        """A missing object is not an error, the delete is idempotent."""
        mock_s3_client.delete_object.side_effect = _client_error(
            "NoSuchKey", "DeleteObject"
        )

        await delete_object(object_key="non-existent-key")

        mock_s3_client.delete_object.assert_called_once_with(
            Bucket=ANY, Key="non-existent-key"
        )

    @pytest.mark.asyncio
    async def test_delete_object_raises_on_access_denied(
        self, mock_s3_client: MagicMock
    ) -> None:
        """A denied delete must not be reported as a successful one.

        This replaces a test that asserted the opposite. Swallowing every
        `ClientError` meant a bucket policy without `s3:DeleteObject`
        turned the purge into a silent no-op, the row went away, the blob
        stayed, and nothing was logged.
        """
        mock_s3_client.delete_object.side_effect = _client_error(
            "AccessDenied", "DeleteObject"
        )

        with pytest.raises(ClientError):
            await delete_object(object_key="uploads/abc123")

    @pytest.mark.asyncio
    async def test_delete_object_raises_on_an_unexpected_error(
        self, mock_s3_client: MagicMock
    ) -> None:
        """Any other failure surfaces too, rather than reading as success."""
        mock_s3_client.delete_object.side_effect = _client_error(
            "InternalError", "DeleteObject"
        )

        with pytest.raises(ClientError):
            await delete_object(object_key="uploads/abc123")
