"""File service for upload, download, and management of blob storage files."""

from __future__ import annotations

import asyncio
import hashlib
import os
from collections.abc import Sequence
from typing import NamedTuple
from uuid import UUID

from fastapi import UploadFile
from sqlmodel.ext.asyncio.session import AsyncSession

from app.core.logging import get_logger
from app.core.settings import settings
from app.core.storage import INLINE_SAFE_MIMETYPES
from app.core.storage import delete_object
from app.core.storage import get_download_url
from app.core.storage import is_thumbnailable
from app.core.storage import strip_image_metadata
from app.core.storage import upload_file
from app.models.file import File
from app.models.user import User
from app.repositories.file_repository import FileRepository

logger = get_logger("service.file")

MAX_UPLOAD_SIZE = 25 * 1024 * 1024  # 25MB


class FileUrls(NamedTuple):
    """Where one stored file can be read from, and its thumbnail if it has one."""

    url: str
    thumbnail_url: str | None


# Magic-byte signatures for content types we can verify without a new
# dependency. A declared `Content-Type` is client-supplied and untrusted
# (see `upload()`), so for every type listed here the actual bytes must
# start with one of its signatures or the upload is rejected. Types not
# listed (`text/plain`, `application/json`, ...) have no reliable magic
# bytes and are passed through unchecked.
_MIME_SIGNATURES: dict[str, tuple[bytes, ...]] = {
    "image/jpeg": (b"\xff\xd8\xff",),
    "image/png": (b"\x89PNG\r\n\x1a\n",),
    "image/gif": (b"GIF87a", b"GIF89a"),
    "application/pdf": (b"%PDF-",),
}


def _mimetype_matches_content(mimetype: str, content: bytes) -> bool:
    """Whether `content`'s magic bytes are consistent with `mimetype`.

    Returns True (no mismatch) for any type without a known signature,
    since those cannot be verified this way.
    """
    if mimetype == "image/webp":
        return content[:4] == b"RIFF" and content[8:12] == b"WEBP"
    signatures = _MIME_SIGNATURES.get(mimetype)
    if signatures is None:
        return True
    return any(content.startswith(signature) for signature in signatures)


class FileServiceError(Exception):
    """Base exception for file service operations."""


class FileTooLargeError(FileServiceError):
    """Raised when an upload exceeds `MAX_UPLOAD_SIZE`.

    Separate from the base error so the route can answer 413 rather than
    letting an oversized upload read as a server fault.
    """


class FileTypeMismatchError(FileServiceError):
    """Raised when the declared `Content-Type` doesn't match the file's bytes.

    A client-supplied `Content-Type` was trusted verbatim, so a caller
    could upload an HTML/SVG payload declared as `image/png` and have it
    served back under an image content type, letting it render inline
    instead of downloading as an attachment.
    """


class FileService:
    """Service for file upload, download, and lifecycle management."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.file_repository = FileRepository(session)

    async def upload(
        self,
        file: UploadFile,
        user: User,
        resource_type: str | None = None,
        resource_id: str | None = None,
    ) -> File:
        """Upload a file with deduplication.

        Computes the content hash and checks for an existing record.
        If found, increments the reference count. Otherwise uploads
        to blob storage and creates a new record.

        Args:
            file: The uploaded file from the request.
            user: The authenticated user uploading the file.
            resource_type: Optional resource type to associate.
            resource_id: Optional resource ID to associate.

        Returns:
            The created ``File`` record.
        """
        # Sanitize filename to prevent path traversal.
        safe_filename = os.path.basename(file.filename or "untitled")
        safe_filename = safe_filename.replace("\x00", "")

        mimetype = file.content_type or "application/octet-stream"

        # Stream the file in chunks to limit memory usage and compute hash.
        # A bytearray avoids the O(n^2) cost of repeated bytes concatenation
        # (each `content += chunk` on bytes reallocates and copies the whole
        # buffer; bytearray.extend() amortizes to O(n) overall).
        buffer = bytearray()
        hash_sha256 = hashlib.sha256()
        while True:
            chunk = await file.read(8192)
            if not chunk:
                break
            buffer.extend(chunk)
            hash_sha256.update(chunk)
            if len(buffer) > MAX_UPLOAD_SIZE:
                raise FileTooLargeError(
                    f"File is too large. The maximum upload size is "
                    f"{MAX_UPLOAD_SIZE} bytes."
                )
        content = bytes(buffer)
        content_hash = hash_sha256.hexdigest()

        # Every other image type is refused rather than stored as it came:
        # the strip below only reads the types it pins a decoder for, so a
        # TIFF or HEIC would otherwise keep the location its camera wrote.
        if (
            mimetype.lower().startswith("image/")
            and mimetype not in INLINE_SAFE_MIMETYPES
        ):
            raise FileTypeMismatchError(
                f"Images of type '{mimetype}' are not accepted."
            )
        if not _mimetype_matches_content(mimetype, content):
            raise FileTypeMismatchError(
                f"File content does not match declared type '{mimetype}'."
            )

        # Before the hash, so the stored bytes and the dedup key agree.
        if is_thumbnailable(mimetype):
            import PIL.Image

            try:
                stripped = await asyncio.to_thread(
                    strip_image_metadata, content, mimetype
                )
            except (
                PIL.Image.DecompressionBombError,
                PIL.Image.DecompressionBombWarning,
            ) as error:
                raise FileTooLargeError(
                    "The image has too many pixels to accept."
                ) from error
            except OSError as error:
                raise FileTypeMismatchError("The image could not be read.") from error
            if stripped is not content:
                content = stripped
                content_hash = hashlib.sha256(content).hexdigest()

        # Fast-path dedup check to skip the storage upload for the common
        # case. Scoped to this uploader, not just the tenant: a colleague's
        # row carries their filename, their visibility and their file ID,
        # and `get_owned` would refuse to hand it back to this caller
        # afterwards, stranding a reference nobody can ever release.
        #
        # This alone is racy (two concurrent uploads of identical content
        # can both miss each other's in-flight row), so the actual insert
        # below is made race-safe via a DB-level unique constraint on
        # `(tenant_id, uploaded_by, content_hash)` plus an atomic upsert.
        existing = await self.file_repository.get_by_content_hash(content_hash, user.id)
        if existing:
            await self.file_repository.increment_reference_count(content_hash, user.id)
            logger.info(
                "file_upload_dedup",
                content_hash=content_hash[:16],
                reference_count=existing.reference_count + 1,
            )
            return existing

        # Upload to blob storage. Thumbnails are generated afterward by a
        # Celery task, not inline, so this doesn't hold the request open.
        object_key, _ = await upload_file(
            content=content, mimetype=mimetype, uploaded_by=user.id
        )

        record, created = await self.file_repository.create_or_increment(
            {
                "filename": safe_filename,
                "mimetype": mimetype,
                "size": len(content),
                "content_hash": content_hash,
                "bucket": settings.STORAGE_BUCKET,
                "object_key": object_key,
                "thumbnail_object_key": None,
                "image_width": None,
                "image_height": None,
                "reference_count": 1,
                "uploaded_by": user.id,
                "resource_type": resource_type,
                "resource_id": resource_id,
            }
        )

        if not created:
            # Lost the race: another upload of identical content committed
            # first. Nothing to clean up, and nothing may be cleaned up.
            # Object keys are content-addressed and tenant-namespaced (see
            # `build_object_key`), so the winner's row points at the exact
            # key this upload just wrote, with the exact same bytes.
            # Deleting it here purged the blob out from under the winner and
            # every later referencer, leaving rows whose downloads 404.
            logger.info(
                "file_upload_dedup_race",
                content_hash=content_hash[:16],
                reference_count=record.reference_count,
            )
            return record

        if is_thumbnailable(mimetype):
            from app.tasks.storage import generate_thumbnail_task

            try:
                generate_thumbnail_task.delay(file_id=str(record.id))
            except Exception:
                logger.warning("thumbnail_task_dispatch_failed", file_id=str(record.id))

        logger.info(
            "file_uploaded",
            file_id=str(record.id),
            filename=record.filename,
            size=record.size,
        )
        return record

    async def get_owned_file(self, file_id: UUID, user: User) -> File:
        """Get a file owned by the current user.

        Raises:
            FileServiceError: If the file is not found or not owned by the user.
        """
        record = await self.file_repository.get_owned(file_id, user.id)
        if not record:
            raise FileServiceError("File not found.")
        return record

    async def get_download_url(self, record: File) -> str:
        """Generate a presigned download URL for a file."""
        return await get_download_url(
            object_key=record.object_key,
            bucket=record.bucket,
            mimetype=record.mimetype,
            filename=record.filename,
        )

    async def get_thumbnail_url(self, record: File) -> str | None:
        """Generate a presigned download URL for the thumbnail, if available."""
        if not record.thumbnail_object_key:
            return None
        return await get_download_url(
            object_key=record.thumbnail_object_key,
            bucket=record.bucket,
        )

    async def urls_for(self, file_ids: Sequence[UUID]) -> dict[UUID, FileUrls]:
        """Presign several files at once, WITHOUT checking ownership.

        This is the one read path that deliberately skips the
        ``uploaded_by`` check every other read applies. It exists for
        responses that embed files someone else uploaded, a feed row
        showing another person's photo and avatar being the motivating
        case, where the endpoint has already decided what this viewer may
        see and the file is part of that decision rather than a separate
        one.

        **The caller owns authorisation.** Handing a file id to this method
        is asserting that the viewer is allowed to see it. Never pass an id
        that arrived from the client unvalidated, and never reach for this
        where ``get_owned_file`` would do.

        Batching matters as much as the missing check: a page of twenty
        rows carrying a few files each would otherwise cost one query and
        one presign round trip per file.

        Args:
            file_ids: The files to presign. Duplicates and unknown ids are
                harmless, and an empty sequence does no work.

        Returns:
            A mapping of file id to its URLs, holding an entry only for
            the ids that resolved to a live file.
        """
        records = await self.file_repository.get_many(file_ids)
        return {
            record.id: FileUrls(
                url=await self.get_download_url(record),
                thumbnail_url=await self.get_thumbnail_url(record),
            )
            for record in records
        }

    async def delete(self, file_id: UUID, user: User) -> None:
        """Soft-delete a file. Purges from storage when reference count reaches zero.

        Args:
            file_id: UUID of the file to delete.
            user: The authenticated user requesting deletion.

        Raises:
            FileServiceError: If the file is not found or not owned.
        """
        record = await self.get_owned_file(file_id, user)
        new_count = await self.file_repository.decrement_reference_count(file_id)

        # One row serves every reference to the same content within a tenant
        # (see `create_or_increment`), so dropping a single reference must
        # not retire the row while others still hold it. Soft-deleting here
        # unconditionally made the row invisible to `get_owned`, so every
        # remaining referencer got "File not found." on a file they still
        # owned, with `reference_count` left stranded above zero.
        if new_count == 0:
            # Delete thumbnail FIRST to avoid orphaned thumbnails if main
            # delete succeeds but thumbnail delete fails.
            if record.thumbnail_object_key:
                await delete_object(
                    object_key=record.thumbnail_object_key,
                    bucket=record.bucket,
                )
            await delete_object(object_key=record.object_key, bucket=record.bucket)
            await self.file_repository.delete(file_id)

        logger.info(
            "file_deleted",
            file_id=str(file_id),
            reference_count=new_count,
        )
