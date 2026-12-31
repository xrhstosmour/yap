"""Tests for FileService."""

from __future__ import annotations

import hashlib
import io
from unittest.mock import AsyncMock
from unittest.mock import MagicMock
from unittest.mock import patch
from uuid import UUID

import PIL.Image
import pytest

from app.core import SYSTEM_TENANT_ID
from app.core.settings import settings
from app.models.file import File
from app.services.file_service import FileService
from app.services.file_service import FileTooLargeError
from app.services.file_service import FileTypeMismatchError

PNG_MAGIC_BYTES = b"\x89PNG\r\n\x1a\n" + b"rest of a fake png"


def _png() -> bytes:
    """A real PNG, for a test whose upload reaches the metadata strip."""
    output = io.BytesIO()
    PIL.Image.new("RGB", (2, 2)).save(output, format="PNG")
    return output.getvalue()


@pytest.fixture
def mock_session() -> MagicMock:
    session = MagicMock()
    session.execute = AsyncMock()
    session.flush = AsyncMock()
    session.add = MagicMock()
    return session


@pytest.fixture
def service(mock_session: MagicMock) -> FileService:
    svc = FileService(mock_session)
    repo = AsyncMock()
    repo.get_by_content_hash = AsyncMock()
    repo.get_owned = AsyncMock()
    repo.get_many = AsyncMock()
    repo.increment_reference_count = AsyncMock()
    repo.create_or_increment = AsyncMock()
    repo.decrement_reference_count = AsyncMock()
    repo.delete = AsyncMock()
    svc.file_repository = repo
    return svc


def make_user(user_id: str | None = None) -> MagicMock:
    user = MagicMock()
    user.id = UUID(user_id or "00000000-0000-0000-0000-000000000001")
    return user


class TestUpload:
    """Tests for upload()."""

    @pytest.mark.asyncio
    async def test_creates_new_record_for_new_file(self, service: FileService) -> None:
        """Should create a new file record when hash is not found."""
        user = make_user()
        mock_file = MagicMock()
        mock_file.filename = "test.txt"
        mock_file.content_type = "text/plain"
        mock_file.read = AsyncMock(side_effect=[b"unique content", b""])

        service.file_repository.get_by_content_hash = AsyncMock(return_value=None)
        new_record = File(
            filename="test.txt",
            mimetype="text/plain",
            size=15,
            content_hash="dummy",
            bucket="default",
            object_key="uploads/abc123",
            reference_count=1,
            uploaded_by=user.id,
        )
        service.file_repository.create_or_increment = AsyncMock(
            return_value=(new_record, True)
        )

        with (
            patch("app.services.file_service.upload_file") as mock_upload,
        ):
            mock_upload.return_value = ("uploads/abc123", "abc123")
            record = await service.upload(mock_file, user)

        assert record.filename == "test.txt"
        assert record.mimetype == "text/plain"
        assert record.reference_count == 1
        service.file_repository.create_or_increment.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_increments_reference_count_for_duplicate(
        self, service: FileService
    ) -> None:
        """Should increment reference_count when hash already exists."""
        user = make_user()
        mock_file = MagicMock()
        mock_file.filename = "dup.txt"
        mock_file.content_type = "text/plain"
        mock_file.read = AsyncMock(side_effect=[b"duplicate content", b""])

        existing = File(
            filename="dup.txt",
            mimetype="text/plain",
            size=10,
            content_hash="abc123",
            bucket="default",
            object_key="uploads/abc123",
            reference_count=1,
            uploaded_by=user.id,
        )
        service.file_repository.get_by_content_hash = AsyncMock(return_value=existing)

        record = await service.upload(mock_file, user)

        assert record is existing
        service.file_repository.increment_reference_count.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_dedup_lookup_is_scoped_to_the_uploader(
        self, service: FileService
    ) -> None:
        """The dedup lookup must name the uploader, not just the tenant.

        Scoped to the tenant alone it matched a colleague's row and handed
        it back: their filename, their visibility, their file ID, plus a
        reference this caller could never release, since `get_owned`
        filters on `uploaded_by`.
        """
        user = make_user()
        mock_file = MagicMock()
        mock_file.filename = "shared.txt"
        mock_file.content_type = "text/plain"
        mock_file.read = AsyncMock(side_effect=[b"content two users share", b""])

        service.file_repository.get_by_content_hash = AsyncMock(return_value=None)
        service.file_repository.create_or_increment = AsyncMock(
            return_value=(
                File(
                    filename="shared.txt",
                    mimetype="text/plain",
                    size=23,
                    content_hash="shared-hash",
                    bucket="default",
                    object_key="uploads/shared",
                    reference_count=1,
                    uploaded_by=user.id,
                ),
                True,
            )
        )

        with patch("app.services.file_service.upload_file") as mock_upload:
            mock_upload.return_value = ("uploads/shared", "shared-hash")
            await service.upload(mock_file, user)

        arguments = service.file_repository.get_by_content_hash.await_args
        assert user.id in arguments.args or user.id in arguments.kwargs.values()
        # The blob is keyed by uploader too, or the two rows collide again.
        assert mock_upload.await_args.kwargs["uploaded_by"] == user.id

    @pytest.mark.asyncio
    async def test_keeps_the_blob_and_returns_winner_when_insert_race_lost(
        self, service: FileService
    ) -> None:
        """Should leave the blob alone when the upsert reveals a concurrent
        upload of identical content already won the race.

        Object keys are content-addressed and tenant-namespaced, so both
        racers wrote the same bytes to the same key. Deleting "the loser's"
        blob deletes the only blob, the one the winner's row points at.
        """
        user = make_user()
        mock_file = MagicMock()
        mock_file.filename = "race.txt"
        mock_file.content_type = "text/plain"
        mock_file.read = AsyncMock(side_effect=[b"raced content", b""])

        service.file_repository.get_by_content_hash = AsyncMock(return_value=None)
        shared_key = f"uploads/{SYSTEM_TENANT_ID}/raced-hash"
        winner = File(
            filename="race.txt",
            mimetype="text/plain",
            size=13,
            content_hash="raced-hash",
            bucket=settings.STORAGE_BUCKET,
            object_key=shared_key,
            reference_count=2,
            uploaded_by=user.id,
        )
        service.file_repository.create_or_increment = AsyncMock(
            return_value=(winner, False)
        )

        with (
            patch("app.services.file_service.upload_file") as mock_upload,
            patch("app.services.file_service.delete_object") as mock_delete,
        ):
            mock_upload.return_value = (shared_key, "raced-hash")
            record = await service.upload(mock_file, user)

        assert record is winner
        mock_delete.assert_not_called()

    @pytest.mark.asyncio
    async def test_dispatches_thumbnail_task_for_new_image(
        self, service: FileService
    ) -> None:
        """Should dispatch generate_thumbnail_task for a newly created image file."""
        user = make_user()
        mock_file = MagicMock()
        mock_file.filename = "photo.png"
        mock_file.content_type = "image/png"
        mock_file.read = AsyncMock(side_effect=[_png(), b""])

        service.file_repository.get_by_content_hash = AsyncMock(return_value=None)
        new_record = File(
            filename="photo.png",
            mimetype="image/png",
            size=11,
            content_hash="dummy",
            bucket="default",
            object_key="uploads/abc123",
            reference_count=1,
            uploaded_by=user.id,
        )
        service.file_repository.create_or_increment = AsyncMock(
            return_value=(new_record, True)
        )

        with (
            patch("app.services.file_service.upload_file") as mock_upload,
            patch("app.tasks.storage.generate_thumbnail_task") as mock_task,
        ):
            mock_upload.return_value = ("uploads/abc123", "abc123")
            await service.upload(mock_file, user)

        mock_task.delay.assert_called_once_with(file_id=str(new_record.id))

    @pytest.mark.asyncio
    async def test_stores_and_hashes_a_photo_without_its_location(
        self, service: FileService
    ) -> None:
        """The stored bytes carry no GPS, and dedup keys on those bytes."""
        exif = PIL.Image.Exif()
        exif[0x8825] = {1: "N", 2: (37.0, 58.0, 0.0)}
        output = io.BytesIO()
        PIL.Image.new("RGB", (4, 4), "red").save(output, format="JPEG", exif=exif)
        user = make_user()
        mock_file = MagicMock()
        mock_file.filename = "photo.jpg"
        mock_file.content_type = "image/jpeg"
        mock_file.read = AsyncMock(side_effect=[output.getvalue(), b""])
        service.file_repository.get_by_content_hash = AsyncMock(return_value=None)
        service.file_repository.create_or_increment = AsyncMock(
            return_value=(MagicMock(), False)
        )

        with patch("app.services.file_service.upload_file") as mock_upload:
            mock_upload.return_value = ("uploads/abc123", "abc123")
            await service.upload(mock_file, user)

        stored = mock_upload.call_args.kwargs["content"]
        record = service.file_repository.create_or_increment.call_args.args[0]
        assert dict(PIL.Image.open(io.BytesIO(stored)).getexif()) == {}
        assert record["content_hash"] == hashlib.sha256(stored).hexdigest()
        assert record["size"] == len(stored)

    @pytest.mark.asyncio
    async def test_refuses_an_image_with_too_many_pixels(
        self, service: FileService
    ) -> None:
        user = make_user()
        mock_file = MagicMock()
        mock_file.filename = "photo.png"
        mock_file.content_type = "image/png"
        mock_file.read = AsyncMock(side_effect=[PNG_MAGIC_BYTES, b""])

        with (
            patch(
                "app.services.file_service.strip_image_metadata",
                side_effect=PIL.Image.DecompressionBombError("too large"),
            ),
            patch("app.services.file_service.upload_file") as mock_upload,
            pytest.raises(FileTooLargeError),
        ):
            await service.upload(mock_file, user)

        mock_upload.assert_not_called()

    @pytest.mark.asyncio
    async def test_refuses_an_image_it_cannot_read(self, service: FileService) -> None:
        user = make_user()
        mock_file = MagicMock()
        mock_file.filename = "photo.png"
        mock_file.content_type = "image/png"
        mock_file.read = AsyncMock(side_effect=[PNG_MAGIC_BYTES, b""])

        with (
            patch(
                "app.services.file_service.strip_image_metadata",
                side_effect=OSError("image file is truncated"),
            ),
            patch("app.services.file_service.upload_file") as mock_upload,
            pytest.raises(FileTypeMismatchError),
        ):
            await service.upload(mock_file, user)

        mock_upload.assert_not_called()

    @pytest.mark.asyncio
    async def test_skips_thumbnail_task_for_non_image(
        self, service: FileService
    ) -> None:
        """Should not dispatch generate_thumbnail_task for a non-image file."""
        user = make_user()
        mock_file = MagicMock()
        mock_file.filename = "test.txt"
        mock_file.content_type = "text/plain"
        mock_file.read = AsyncMock(side_effect=[b"unique content", b""])

        service.file_repository.get_by_content_hash = AsyncMock(return_value=None)
        new_record = File(
            filename="test.txt",
            mimetype="text/plain",
            size=15,
            content_hash="dummy",
            bucket="default",
            object_key="uploads/abc123",
            reference_count=1,
            uploaded_by=user.id,
        )
        service.file_repository.create_or_increment = AsyncMock(
            return_value=(new_record, True)
        )

        with (
            patch("app.services.file_service.upload_file") as mock_upload,
            patch("app.tasks.storage.generate_thumbnail_task") as mock_task,
        ):
            mock_upload.return_value = ("uploads/abc123", "abc123")
            await service.upload(mock_file, user)

        mock_task.delay.assert_not_called()

    @pytest.mark.asyncio
    async def test_rejects_content_that_does_not_match_declared_mimetype(
        self, service: FileService
    ) -> None:
        """A declared `image/png` whose bytes are not a PNG must be rejected.

        `Content-Type` is client-supplied and untrusted: without a magic-byte
        check, an HTML/SVG payload declared as an image type would be
        accepted and later served back under that image content type.
        """
        user = make_user()
        mock_file = MagicMock()
        mock_file.filename = "fake.png"
        mock_file.content_type = "image/png"
        mock_file.read = AsyncMock(side_effect=[b"<script>alert(1)</script>", b""])

        with pytest.raises(FileTypeMismatchError):
            await service.upload(mock_file, user)

        service.file_repository.create_or_increment.assert_not_awaited()

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("filename", "mimetype"),
        [
            ("photo.tiff", "image/tiff"),
            ("photo.heic", "image/heic"),
            ("photo.png", "image/PNG"),
        ],
    )
    async def test_refuses_an_image_type_whose_metadata_it_cannot_strip(
        self, service: FileService, filename: str, mimetype: str
    ) -> None:
        """Only images whose location can be stripped are stored. Any other
        image type would keep the GPS its camera wrote into it."""
        user = make_user()
        mock_file = MagicMock()
        mock_file.filename = filename
        mock_file.content_type = mimetype
        mock_file.read = AsyncMock(side_effect=[PNG_MAGIC_BYTES, b""])

        with (
            patch("app.services.file_service.upload_file") as mock_upload,
            pytest.raises(FileTypeMismatchError, match="not accepted"),
        ):
            await service.upload(mock_file, user)

        mock_upload.assert_not_called()

    @pytest.mark.asyncio
    async def test_allows_content_without_a_known_signature(
        self, service: FileService
    ) -> None:
        """A type with no magic-byte signature (e.g. `text/plain`) passes
        through unchecked, since it cannot be verified this way."""
        user = make_user()
        mock_file = MagicMock()
        mock_file.filename = "notes.txt"
        mock_file.content_type = "text/plain"
        mock_file.read = AsyncMock(side_effect=[b"just some notes", b""])

        service.file_repository.get_by_content_hash = AsyncMock(return_value=None)
        new_record = File(
            filename="notes.txt",
            mimetype="text/plain",
            size=15,
            content_hash="dummy",
            bucket="default",
            object_key="uploads/abc123",
            reference_count=1,
            uploaded_by=user.id,
        )
        service.file_repository.create_or_increment = AsyncMock(
            return_value=(new_record, True)
        )

        with patch("app.services.file_service.upload_file") as mock_upload:
            mock_upload.return_value = ("uploads/abc123", "abc123")
            record = await service.upload(mock_file, user)

        assert record is new_record


class TestDelete:
    """Tests for delete()."""

    @pytest.mark.asyncio
    async def test_purges_from_storage_when_count_reaches_zero(
        self, service: FileService
    ) -> None:
        """Should delete from blob storage when reference_count hits zero."""
        user = make_user()
        file_id = UUID("00000000-0000-0000-0000-000000000002")

        record = File(
            id=file_id,
            filename="test.txt",
            mimetype="text/plain",
            size=10,
            content_hash="abc123",
            bucket="default",
            object_key="uploads/abc123",
            reference_count=1,
            uploaded_by=user.id,
        )
        service.file_repository.get_owned = AsyncMock(return_value=record)
        service.file_repository.decrement_reference_count = AsyncMock(return_value=0)

        with patch("app.services.file_service.delete_object") as mock_delete:
            await service.delete(file_id, user)

        mock_delete.assert_called_once_with(
            object_key="uploads/abc123", bucket="default"
        )
        service.file_repository.delete.assert_awaited_once_with(file_id)

    @pytest.mark.asyncio
    async def test_keeps_the_row_while_other_references_remain(
        self, service: FileService
    ) -> None:
        """Should only decrement while other references still hold the row.

        Deduplication gives every reference to the same content within a
        tenant one shared row. Soft-deleting it on the first delete hid the
        file from every other referencer that still owned it.
        """
        user = make_user()
        file_id = UUID("00000000-0000-0000-0000-000000000003")

        record = File(
            id=file_id,
            filename="shared.txt",
            mimetype="text/plain",
            size=10,
            content_hash="abc123",
            bucket="default",
            object_key="uploads/abc123",
            thumbnail_object_key="thumbnails/abc123",
            reference_count=2,
            uploaded_by=user.id,
        )
        service.file_repository.get_owned = AsyncMock(return_value=record)
        service.file_repository.decrement_reference_count = AsyncMock(return_value=1)

        with patch("app.services.file_service.delete_object") as mock_delete:
            await service.delete(file_id, user)

        mock_delete.assert_not_called()
        service.file_repository.delete.assert_not_awaited()


class TestUrlsFor:
    """Tests for urls_for()."""

    @staticmethod
    def _record(file_id: str, thumbnail: str | None) -> MagicMock:
        """Build a stand-in file row with only the fields presigning reads.

        Args:
            file_id: UUID string for the row.
            thumbnail: Thumbnail object key, or None when it has none.

        Returns:
            A mock file record.
        """
        record = MagicMock()
        record.id = UUID(file_id)
        record.bucket = "my-bucket"
        record.object_key = f"uploads/{file_id}"
        record.mimetype = "image/png"
        record.filename = f"{file_id}.png"
        record.thumbnail_object_key = thumbnail
        return record

    @pytest.mark.asyncio
    async def test_resolves_files_it_does_not_own(self, service: FileService) -> None:
        """Should presign a file without any ownership check.

        This is the whole point of the method, so it is the first thing
        pinned: nothing in the call names a user.
        """
        record = self._record("00000000-0000-0000-0000-0000000000aa", None)
        service.file_repository.get_many = AsyncMock(return_value=[record])

        with patch(
            "app.services.file_service.get_download_url",
            new=AsyncMock(return_value="https://example.test/signed"),
        ):
            urls = await service.urls_for([record.id])

        assert urls[record.id].url == "https://example.test/signed"
        assert urls[record.id].thumbnail_url is None

    @pytest.mark.asyncio
    async def test_includes_the_thumbnail_when_there_is_one(
        self, service: FileService
    ) -> None:
        """Should carry the thumbnail URL for a file that has one."""
        record = self._record(
            "00000000-0000-0000-0000-0000000000bb", "thumbnails/bb.png"
        )
        service.file_repository.get_many = AsyncMock(return_value=[record])

        with patch(
            "app.services.file_service.get_download_url",
            new=AsyncMock(side_effect=["https://example.test/full", "https://t/thumb"]),
        ):
            urls = await service.urls_for([record.id])

        assert urls[record.id].url == "https://example.test/full"
        assert urls[record.id].thumbnail_url == "https://t/thumb"

    @pytest.mark.asyncio
    async def test_loads_every_id_in_one_query(self, service: FileService) -> None:
        """Should hit the repository once for the whole batch.

        A query per file is the cost this method exists to avoid, so a
        regression to one-at-a-time has to fail the suite.
        """
        records = [
            self._record("00000000-0000-0000-0000-0000000000c1", None),
            self._record("00000000-0000-0000-0000-0000000000c2", None),
            self._record("00000000-0000-0000-0000-0000000000c3", None),
        ]
        service.file_repository.get_many = AsyncMock(return_value=records)

        with patch(
            "app.services.file_service.get_download_url",
            new=AsyncMock(return_value="https://example.test/signed"),
        ):
            urls = await service.urls_for([record.id for record in records])

        assert len(urls) == 3
        service.file_repository.get_many.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_omits_ids_that_did_not_resolve(self, service: FileService) -> None:
        """Should return no entry for a file that no longer exists.

        The caller reads the mapping rather than assuming an entry per id,
        so a reference to a deleted file renders as nothing instead of
        breaking the whole response.
        """
        record = self._record("00000000-0000-0000-0000-0000000000dd", None)
        missing = UUID("00000000-0000-0000-0000-0000000000ee")
        service.file_repository.get_many = AsyncMock(return_value=[record])

        with patch(
            "app.services.file_service.get_download_url",
            new=AsyncMock(return_value="https://example.test/signed"),
        ):
            urls = await service.urls_for([record.id, missing])

        assert set(urls) == {record.id}
