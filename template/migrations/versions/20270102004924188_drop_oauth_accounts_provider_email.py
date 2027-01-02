"""Drop oauth_accounts.provider_email

The column held the address a provider returned, in plain text, beside the
encrypted one on the user. Nothing read it. The downgrade brings the column
back empty, the addresses are gone.

Revision ID: 20270102004924188
Revises: 20270102003310939
Create Date: 2027-01-02 00:49:24.188000+00:00

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "20270102004924188"
down_revision: Union[str, None] = "20270102003310939"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.drop_column("oauth_accounts", "provider_email")


def downgrade() -> None:
    op.add_column(
        "oauth_accounts",
        sa.Column("provider_email", sa.String(length=255), nullable=True),
    )
