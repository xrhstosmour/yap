"""The database refuses values the code never writes."""

from __future__ import annotations

from uuid import uuid4

import pytest
from sqlalchemy.exc import IntegrityError
from sqlmodel.ext.asyncio.session import AsyncSession

from app.models.file import File
from app.models.outbox import OutboxEvent
from app.models.user import User


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"status": "stuck"}, "ck_outbox_events_status"),
        ({"retry_count": -1}, "ck_outbox_events_retry_count"),
    ],
)
async def test_an_event_nothing_would_pick_up_is_refused(
    session: AsyncSession, values: dict[str, object], constraint: str
) -> None:
    """A script or an admin page writes past the publisher's own values."""
    session.add(OutboxEvent(event_type="user.created", **values))

    with pytest.raises(IntegrityError, match=constraint):
        await session.flush()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("values", "constraint"),
    [
        ({"size": -1}, "ck_files_size"),
        ({"reference_count": -1}, "ck_files_reference_count"),
    ],
)
async def test_a_file_with_a_negative_count_is_refused(
    session: AsyncSession, values: dict[str, object], constraint: str
) -> None:
    """A count below zero would delete an object something still uses."""
    uploader = User(email=f"{uuid4()}@example.com", hashed_password="hash")
    session.add(uploader)
    await session.flush()
    session.add(
        File(
            **{
                "filename": "a.png",
                "mimetype": "image/png",
                "size": 1,
                "content_hash": "0" * 64,
                "bucket": "files",
                "object_key": "a.png",
                "uploaded_by": uploader.id,
                **values,
            }
        )
    )

    with pytest.raises(IntegrityError, match=constraint):
        await session.flush()
