"""Blob storage service for S3-compatible object storage.

Provides upload, download, delete, and presigned URL generation.
Image files get a thumbnail and dimensions generated asynchronously
after upload by ``app.tasks.storage.generate_thumbnail_task``.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import re
import warnings
from typing import TYPE_CHECKING
from typing import Any
from urllib.parse import quote
from uuid import UUID

if TYPE_CHECKING:
    import PIL.Image

from app.core import SYSTEM_TENANT_ID
from app.core.logging import get_logger
from app.core.settings import settings
from app.core.tenant import get_current_tenant_id

logger = get_logger("storage")

_cached_s3_client: Any | None = None

# Caps the decoded pixel count `PIL.Image.open` will accept, guarding
# against a "decompression bomb": a small compressed file (a few KB) that
# decodes to gigabytes of raw pixel data and exhausts memory. Sized
# relative to the 25MB upload ceiling (`file_service.MAX_UPLOAD_SIZE`): at
# 3 bytes/pixel for a decoded RGB frame, 50 megapixels caps decoded size
# at roughly 150MB, generous headroom over the compressed upload without
# leaving PIL's much higher default (~89 megapixels) in effect.
MAX_IMAGE_PIXELS = 50_000_000

# Mimetypes safe to render inline in a browser response. Anything not in
# this set forces `Content-Disposition: attachment` in `get_download_url`,
# an allowlist rather than an `image/*` prefix test because `image/svg+xml`
# also starts with `"image/"` but can embed `<script>` that executes when
# rendered inline, exactly what forcing an attachment is meant to prevent.
# Kept to the types `file_service._MIME_SIGNATURES` can actually verify by
# magic bytes, so nothing renders inline on the strength of an unverified
# declared type.
INLINE_SAFE_MIMETYPES = frozenset(
    {"image/jpeg", "image/png", "image/gif", "image/webp"}
)

# The one Pillow decoder each image type that gets a thumbnail is read
# with. Left to itself Pillow guesses the format from the bytes and will
# open any of the dozens it supports, so an upload declared as a photo
# could reach a decoder for a format nobody meant to accept.
_IMAGE_FORMATS = {"image/jpeg": "JPEG", "image/png": "PNG", "image/webp": "WEBP"}

# boto3/botocore error codes head_bucket raises when the bucket is missing.
_BUCKET_NOT_FOUND_CODES = {"404", "NoSuchBucket"}

# The only delete_object failures that mean "the object is already gone".
# Every S3-compatible server answers a delete for a missing key with a
# success, so in
# practice these are belt and braces. Anything outside this set, AccessDenied
# above all, means the delete did not happen.
_OBJECT_NOT_FOUND_CODES = {"404", "NoSuchKey"}


def _s3_client() -> Any:  # noqa: ANN401
    """Return a cached boto3 S3 client, creating it on first call.

    boto3 clients are thread-safe and safe to reuse across calls.
    """
    global _cached_s3_client
    if _cached_s3_client is None:
        import boto3

        session = boto3.Session(
            aws_access_key_id=settings.STORAGE_ACCESS_KEY,
            aws_secret_access_key=settings.STORAGE_SECRET_KEY,
            region_name=settings.STORAGE_REGION,
        )
        kwargs: dict[str, Any] = {}
        if settings.STORAGE_ENDPOINT:
            kwargs["endpoint_url"] = settings.STORAGE_ENDPOINT
            # A self-hosted gateway is addressed by path rather than by
            # virtual host, and signs with SigV4.
            kwargs["config"] = boto3.session.Config(signature_version="s3v4")
        _cached_s3_client = session.client("s3", **kwargs)
    return _cached_s3_client


async def _ensure_bucket(bucket: str) -> None:
    """Create the bucket if it does not exist (idempotent)."""
    from botocore.exceptions import ClientError

    client = _s3_client()
    try:
        await asyncio.to_thread(client.head_bucket, Bucket=bucket)
    except ClientError as error:
        error_code = error.response.get("Error", {}).get("Code", "")
        if error_code not in _BUCKET_NOT_FOUND_CODES:
            logger.error(
                "bucket_head_check_failed",
                bucket=bucket,
                error_code=error_code,
                error=str(error),
            )
            raise
        await asyncio.to_thread(client.create_bucket, Bucket=bucket)


def _build_thumbnail(content: bytes, mimetype: str) -> tuple[int, int, bytes]:
    """Decode an image and build a thumbnail (CPU-bound, run off the event loop).

    Args:
        content: Raw image bytes.
        mimetype: MIME type of the source image.

    Returns:
        Tuple of (width, height, thumbnail_bytes).

    Raises:
        PIL.Image.DecompressionBombError: If the image decodes to more than
            twice `MAX_IMAGE_PIXELS`.
        PIL.Image.DecompressionBombWarning: If the image decodes to more
            than `MAX_IMAGE_PIXELS` but at most twice that. PIL only warns,
            rather than raising `DecompressionBombError`, in that band, so
            the warning is escalated to an exception here to make
            `MAX_IMAGE_PIXELS` the real ceiling rather than double it.
        PIL.UnidentifiedImageError: If the bytes are not the format
            `mimetype` declares, see `_open_image`.
    """
    import PIL.Image

    # A module-global on PIL's side. Every caller wants the same cap, so
    # there is nothing to scope per-call, set once rather than saved and
    # restored around each call: a per-call save/restore would race under
    # concurrent `asyncio.to_thread` calls, one call's `finally` could
    # restore PIL's much higher default while another call is still
    # relying on the guard being in effect.
    PIL.Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    with warnings.catch_warnings():
        warnings.simplefilter("error", PIL.Image.DecompressionBombWarning)
        img = _open_image(content, mimetype)
        width, height = img.size

        # Generate thumbnail (800px max dimension).
        thumb = img.copy()
        thumb.thumbnail((800, 800), PIL.Image.LANCZOS)  # type: ignore[attr-defined]
        thumb_buffer = io.BytesIO()
        # The source's own format, as the thumbnail is stored under the
        # source's mimetype.
        thumb.save(thumb_buffer, format=_IMAGE_FORMATS[mimetype])

    return width, height, thumb_buffer.getvalue()


def _open_image(content: bytes, mimetype: str) -> PIL.Image.Image:
    """Open `content` with the one decoder its declared type allows.

    Raises:
        PIL.UnidentifiedImageError: If `mimetype` has no decoder in
            `_IMAGE_FORMATS`, or the bytes are not that format.
    """
    import PIL.Image

    image_format = _IMAGE_FORMATS.get(mimetype)
    if image_format is None:
        raise PIL.UnidentifiedImageError(f"No decoder is allowed for '{mimetype}'.")
    return PIL.Image.open(io.BytesIO(content), formats=[image_format])


def strip_image_metadata(content: bytes, mimetype: str) -> bytes:
    """Return an image without its EXIF, the camera's location included.

    A phone writes where a photo was taken into it, and the original is
    what other people download. Only re-encoded when there is metadata to
    drop, upright as the orientation tag said, keeping its colour profile.
    Animations are returned as they came.

    Raises:
        PIL.Image.DecompressionBombError: If the image decodes to more than
            `MAX_IMAGE_PIXELS`, as `_build_thumbnail` refuses.
        OSError: If the bytes are not the format `mimetype` declares, or
            their metadata or pixels cannot be read. Such an image cannot
            be stored without the risk of keeping its location.
    """
    import PIL.Image
    import PIL.ImageOps

    PIL.Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
    with warnings.catch_warnings():
        warnings.simplefilter("error", PIL.Image.DecompressionBombWarning)
        image = _open_image(content, mimetype)
        exif = image.getexif()
        frames = getattr(image, "n_frames", 1)
        # Re-encoding an animation would keep only its first frame.
        if not exif or frames > 1:
            return content
        image_format = image.format
        icc_profile = image.info.get("icc_profile")
        upright = PIL.ImageOps.exif_transpose(image)

    options: dict[str, Any] = {"exif": b""}
    if icc_profile:
        options["icc_profile"] = icc_profile
    if image_format == "JPEG":
        options["quality"] = 95
    output = io.BytesIO()
    upright.save(output, format=image_format, **options)
    return output.getvalue()


def _attachment_disposition(filename: str | None) -> str:
    """Build a `Content-Disposition: attachment` value for `filename`.

    Sets both a quoted ASCII `filename` fallback (stripped of characters
    that could otherwise break out of the quoted string or inject a
    header value) and an RFC 5987 `filename*` for clients that honor it,
    which round-trips non-ASCII names correctly instead of mangling them.
    """
    if not filename:
        return "attachment"
    # Control characters go too: a CR or LF in a header value is a second
    # header, and not every storage gateway refuses it.
    safe_ascii = re.sub(
        r'[\x00-\x1f\x7f"]', "", filename.encode("ascii", "ignore").decode()
    )
    encoded = quote(filename, safe="")
    return f"attachment; filename=\"{safe_ascii}\"; filename*=UTF-8''{encoded}"


def is_thumbnailable(mimetype: str) -> bool:
    """Whether a mimetype is an image type that gets a generated thumbnail.

    The same types have their metadata stripped on upload, and are the
    only ones Pillow decodes at all.
    """
    return mimetype in _IMAGE_FORMATS


def build_object_key(
    prefix: str,
    content_hash: str,
    uploaded_by: UUID,
    tenant_id: UUID | None = None,
) -> str:
    """Build a content-addressed object key namespaced by tenant and uploader.

    Deduplication is per uploader, not per tenant and not global (see the
    ``File`` model docstring): every distinct uploader of identical bytes
    owns a row and owns a storage object. A key that stops at the tenant
    breaks that, two of that tenant's rows point at one object, so the
    moment the first uploader's ``reference_count`` hits zero its purge
    deletes the bytes the second still references and every download 404s.

    Falls back to ``SYSTEM_TENANT_ID`` when no tenant context is set,
    matching how ``BaseRepository`` fills ``tenant_id`` on insert, so the
    key always names the same tenant as the row that stores it.

    Args:
        prefix: Key namespace, ``uploads`` or ``thumbnails``.
        content_hash: SHA-256 hash of the content.
        uploaded_by: ID of the user the stored row belongs to.
        tenant_id: Owning tenant. Defaults to the current tenant context.

    Returns:
        The object key to store the content under.
    """
    if tenant_id is None:
        tenant_id = get_current_tenant_id()
    return f"{prefix}/{tenant_id or SYSTEM_TENANT_ID}/{uploaded_by}/{content_hash}"


async def upload_object(
    object_key: str,
    content: bytes,
    mimetype: str,
    bucket: str | None = None,
) -> None:
    """Upload raw bytes to blob storage under the given key.

    Args:
        object_key: The object key to store the content under.
        content: Raw bytes to upload.
        mimetype: MIME type of the content.
        bucket: Storage bucket. Defaults to ``settings.STORAGE_BUCKET``.
    """
    bucket = bucket or settings.STORAGE_BUCKET
    await _ensure_bucket(bucket)
    client = _s3_client()
    await asyncio.to_thread(
        client.put_object,
        Bucket=bucket,
        Key=object_key,
        Body=content,
        ContentType=mimetype,
    )


async def download_object(object_key: str, bucket: str | None = None) -> bytes:
    """Download raw bytes from blob storage.

    Args:
        object_key: The object key to fetch.
        bucket: Storage bucket. Defaults to ``settings.STORAGE_BUCKET``.

    Returns:
        Raw object bytes.
    """
    bucket = bucket or settings.STORAGE_BUCKET
    client = _s3_client()
    response = await asyncio.to_thread(client.get_object, Bucket=bucket, Key=object_key)
    data: bytes = await asyncio.to_thread(response["Body"].read)
    return data


async def upload_file(
    content: bytes,
    mimetype: str,
    uploaded_by: UUID,
    bucket: str | None = None,
) -> tuple[str, str]:
    """Upload file bytes to blob storage.

    Computes the SHA-256 hash and uploads the original to object storage.
    Image thumbnails and dimensions are generated afterward by
    ``app.tasks.storage.generate_thumbnail_task``, not inline, so this
    call doesn't hold the request open for the resize.

    Args:
        content: Raw file bytes.
        mimetype: MIME type of the file.
        uploaded_by: ID of the user the stored row will belong to.
        bucket: Storage bucket. Defaults to ``settings.STORAGE_BUCKET``.

    Returns:
        Tuple of (object_key, content_hash).
    """
    bucket = bucket or settings.STORAGE_BUCKET
    content_hash = hashlib.sha256(content).hexdigest()
    object_key = build_object_key("uploads", content_hash, uploaded_by)

    await upload_object(object_key, content, mimetype, bucket=bucket)

    return object_key, content_hash


async def get_download_url(
    object_key: str,
    bucket: str | None = None,
    expires_in: int = 3600,
    mimetype: str | None = None,
    filename: str | None = None,
) -> str:
    """Generate a presigned download URL for an object.

    Args:
        object_key: The object key in the bucket.
        bucket: Storage bucket. Defaults to ``settings.STORAGE_BUCKET``.
        expires_in: URL expiry in seconds (default 1 hour).
        mimetype: MIME type of the object. When given and not one of
            ``INLINE_SAFE_MIMETYPES``, the URL forces
            ``Content-Disposition: attachment`` so a browser downloads
            rather than renders the response. An allowlist rather than an
            ``image/*`` prefix test, since ``image/svg+xml`` also matches
            that prefix but can embed ``<script>`` that executes when
            rendered inline, the same class of risk as an uploaded
            HTML/JS file served inline.
        filename: Original filename to suggest in the attachment
            disposition, when forcing one.

    Returns:
        Presigned URL string.
    """
    from typing import cast

    client = _s3_client()
    bucket = bucket or settings.STORAGE_BUCKET
    parameters: dict[str, Any] = {"Bucket": bucket, "Key": object_key}
    if mimetype is not None:
        # The verified type from the row, not whatever `ContentType` the
        # last write to this key stored. Keys are content hashes, so two
        # uploads of the same bytes declared as different types share one
        # object, and the later write would otherwise decide how a browser
        # renders a URL whose disposition was chosen for the other type.
        parameters["ResponseContentType"] = mimetype
    if mimetype is not None and mimetype not in INLINE_SAFE_MIMETYPES:
        parameters["ResponseContentDisposition"] = _attachment_disposition(filename)

    # The signature covers a timestamp at second resolution, so signing the
    # same object twice produces two different URLs. Clients cache images by
    # URL, so a feed that embeds these was re-downloading every photo and
    # every avatar on each load, having just been handed a new address for
    # bytes it already had.
    #
    # Cached for half the validity rather than all of it, so a URL handed
    # out at the end of the window still has half its life left to be
    # fetched with.
    cache_key = _download_url_cache_key(bucket, object_key, parameters)
    cached = await _cached_download_url(cache_key)
    if cached is not None:
        return cached

    # `Params`, not `Parameters`: boto3 rejects the latter outright, so
    # every download URL raised `TypeError` rather than being signed.
    url = await asyncio.to_thread(
        client.generate_presigned_url,
        "get_object",
        Params=parameters,
        ExpiresIn=expires_in,
    )
    await _remember_download_url(cache_key, cast(str, url), expires_in // 2)
    return cast(str, url)


def _download_url_cache_key(
    bucket: str,
    object_key: str,
    parameters: dict[str, Any],
) -> str:
    """The cache key for one signed URL.

    The disposition is part of it because the same object signed with and
    without one is two different URLs, and handing out the wrong one would
    make a browser download a photo instead of showing it.
    """
    disposition = parameters.get("ResponseContentDisposition", "")
    digest = hashlib.sha256(
        f"{bucket}\n{object_key}\n{disposition}".encode()
    ).hexdigest()
    return f"presigned_url:{digest}"


async def _cached_download_url(cache_key: str) -> str | None:
    """Read a previously signed URL, or None.

    Redis being unavailable must not stop a download, so a failure here
    falls through to signing a fresh URL.
    """
    from app.core.cache import get_cache

    try:
        cached = await (await get_cache()).get(cache_key)
    except Exception:
        return None
    return cached if isinstance(cached, str) else None


async def _remember_download_url(cache_key: str, url: str, ttl: int) -> None:
    """Keep a signed URL so the next caller is handed the same one."""
    from app.core.cache import get_cache

    if ttl <= 0:
        return
    try:
        await (await get_cache()).set(cache_key, url, ttl=ttl)
    except Exception:
        logger.warning("presigned_url_cache_write_failed", object_key=cache_key)


async def delete_object(
    object_key: str,
    bucket: str | None = None,
) -> None:
    """Delete an object from blob storage.

    A missing object is not an error, the delete is idempotent. Anything
    else is, and is raised. Swallowing every `ClientError` meant a bucket
    policy that denied `s3:DeleteObject` turned every purge into a silent
    no-op: the row went away, the blob stayed, and storage grew without
    bound with nothing in the logs to show for it.

    Args:
        object_key: The object key to delete.
        bucket: Storage bucket. Defaults to ``settings.STORAGE_BUCKET``.

    Raises:
        ClientError: If the object could not be deleted.
    """
    from botocore.exceptions import ClientError

    client = _s3_client()
    bucket = bucket or settings.STORAGE_BUCKET
    try:
        await asyncio.to_thread(client.delete_object, Bucket=bucket, Key=object_key)
    except ClientError as error:
        error_code = error.response.get("Error", {}).get("Code", "")
        if error_code not in _OBJECT_NOT_FOUND_CODES:
            logger.error(
                "storage_object_delete_failed",
                bucket=bucket,
                object_key=object_key,
                error_code=error_code,
                error=str(error),
            )
            raise
        logger.debug(
            "storage_object_already_absent",
            bucket=bucket,
            object_key=object_key,
        )
