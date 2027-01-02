"""Drop indexes another one covers

Each of these columns already leads a unique constraint or a longer index,
which answers the same lookups. The extra index only slowed every write.

Revision ID: 20270102003310914
Revises: 20270102003310888
Create Date: 2027-01-02 00:33:10.914000+00:00

"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "20270102003310914"
down_revision: Union[str, None] = "20270102003310888"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEXES = (
    ("ix_device_tokens_user_id", "device_tokens", "user_id"),
    ("ix_notification_preferences_user_id", "notification_preferences", "user_id"),
    ("ix_oauth_accounts_provider", "oauth_accounts", "provider"),
    ("ix_oauth_accounts_user_id", "oauth_accounts", "user_id"),
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table, _ in INDEXES:
            op.drop_index(
                op.f(name),
                table_name=table,
                if_exists=True,
                postgresql_concurrently=True,
            )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table, column in INDEXES:
            op.create_index(
                op.f(name),
                table,
                [column],
                unique=False,
                if_not_exists=True,
                postgresql_concurrently=True,
            )
