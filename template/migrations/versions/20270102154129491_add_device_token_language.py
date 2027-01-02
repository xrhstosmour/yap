"""Add the language of a registered device

Nullable with no default, so it is filled the next time each app registers
and a device that never does again stays unknown.

Revision ID: 20270102154129491
Revises: 20270102145336408
Create Date: 2027-01-02 15:41:29.491023+00:00

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "20270102154129491"
down_revision: Union[str, None] = "20270102145336408"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "device_tokens",
        sa.Column("language", sa.String(length=35), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("device_tokens", "language")
