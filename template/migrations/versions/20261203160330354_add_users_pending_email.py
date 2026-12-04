"""Add `users.pending_email`

An email change waits here until its link is opened, so the account keeps its
proven address until then. Encrypted like `email`, and with no hash, since
nothing looks an account up by the address it is moving to.

Revision ID: 20261203160330354
Revises: 20261105130356422
Create Date: 2026-12-03 16:03:30.354000+00:00

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "20261203160330354"
down_revision: Union[str, None] = "20261105130356422"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "users",
        sa.Column("pending_email", sa.String(length=512), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("users", "pending_email")
