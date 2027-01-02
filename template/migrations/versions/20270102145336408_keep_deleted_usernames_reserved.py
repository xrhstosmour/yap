"""Keep deleted usernames reserved

A username was free again once its account was deleted, so somebody else
could take it and pass as the person who left. An account an admin deletes
keeps its username on its own row, which the unique index now counts. An
account its owner erases keeps only a hash of it.

Accounts erased before this release left no trace of their username, so
those stay free.

Run it again if the unique index fails to build, which happens when a
username of a deleted account is taken while it runs.

Revision ID: 20270102145336408
Revises: 20270102004924188
Create Date: 2027-01-02 14:53:36.408000+00:00

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "20270102145336408"
down_revision: Union[str, None] = "20270102004924188"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

UNIQUE_INDEX = "uq_users_username_normalized"
LIVE_UNIQUE_INDEX = "uq_users_username_normalized_live"
HASH_INDEX = "ix_users_erased_username_hash"

# A username reused while that was allowed stays with the live account, or
# with the one deleted last, and the older rows give it up.
CLEAR_REUSED_USERNAMES = """
    UPDATE users AS deleted
    SET username = NULL, username_normalized = NULL
    WHERE deleted.deleted_at IS NOT NULL
      AND EXISTS (
        SELECT 1
        FROM users AS other
        WHERE other.username_normalized = deleted.username_normalized
          AND other.id <> deleted.id
          AND (
            other.deleted_at IS NULL
            OR (other.deleted_at, other.id) > (deleted.deleted_at, deleted.id)
          )
      )
"""


def upgrade() -> None:
    op.execute(CLEAR_REUSED_USERNAMES)
    op.add_column(
        "users",
        sa.Column("erased_username_hash", sa.String(length=64), nullable=True),
        if_not_exists=True,
    )
    with op.get_context().autocommit_block():
        # An interrupted build leaves an invalid index under its name.
        for name in (UNIQUE_INDEX, HASH_INDEX):
            op.drop_index(
                name, table_name="users", if_exists=True, postgresql_concurrently=True
            )
        op.create_index(
            UNIQUE_INDEX,
            "users",
            ["username_normalized"],
            unique=True,
            postgresql_concurrently=True,
        )
        op.drop_index(
            LIVE_UNIQUE_INDEX,
            table_name="users",
            if_exists=True,
            postgresql_concurrently=True,
        )
        op.create_index(
            HASH_INDEX,
            "users",
            ["erased_username_hash"],
            postgresql_where=sa.text("erased_username_hash IS NOT NULL"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index(
            LIVE_UNIQUE_INDEX,
            table_name="users",
            if_exists=True,
            postgresql_concurrently=True,
        )
        op.create_index(
            LIVE_UNIQUE_INDEX,
            "users",
            ["username_normalized"],
            unique=True,
            postgresql_where=sa.text("deleted_at IS NULL"),
            postgresql_concurrently=True,
        )
        for name in (UNIQUE_INDEX, HASH_INDEX):
            op.drop_index(
                name, table_name="users", if_exists=True, postgresql_concurrently=True
            )
    op.drop_column("users", "erased_username_hash")
