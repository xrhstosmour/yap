"""Count live rows only in the uniques of users, tenants and flags

Rows are soft deleted, and the lookups answer that the address, handle, slug
or flag name of a deleted row is free. The plain unique constraints still
counted that row, so using the value again passed the check and failed on
insert. Handles are unique on their folded form, which is what the lookup
compares, so two spellings cannot both land when claimed at the same moment.

Each new index is built before the old one goes, so nothing is ever without
one. Building fails if two live accounts already hold one handle in two
spellings, rename one of them and run it again.

Revision ID: 20270102003310888
Revises: 20261218193031341
Create Date: 2027-01-02 00:33:10.888000+00:00

"""

from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = "20270102003310888"
down_revision: Union[str, None] = "20261218193031341"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# New index, its table and its column.
INDEXES = (
    ("uq_users_email_hash_live", "users", "email_hash"),
    ("uq_users_username_normalized_live", "users", "username_normalized"),
    ("uq_tenants_slug_live", "tenants", "slug"),
    ("uq_feature_flags_name_live", "feature_flags", "name"),
)

# Plain indexes the new ones replace, and whether each was unique.
REPLACED = (
    ("ix_users_email_hash", "users", "email_hash", True),
    ("ix_users_username_normalized", "users", "username_normalized", False),
    ("ix_feature_flags_name", "feature_flags", "name", True),
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table, column in INDEXES:
            # An interrupted build leaves an invalid index under this name.
            op.drop_index(
                name, table_name=table, if_exists=True, postgresql_concurrently=True
            )
            op.create_index(
                name,
                table,
                [column],
                unique=True,
                postgresql_where=sa.text("deleted_at IS NULL"),
                postgresql_concurrently=True,
            )
        for name, table, _, _ in REPLACED:
            op.drop_index(
                op.f(name),
                table_name=table,
                if_exists=True,
                postgresql_concurrently=True,
            )
    op.drop_constraint("uq_users_username", "users", type_="unique")
    op.drop_constraint("tenants_slug_key", "tenants", type_="unique")


def downgrade() -> None:
    # Fails while a live row reuses the value of a deleted one, which the
    # plain constraints cannot hold.
    op.create_unique_constraint("tenants_slug_key", "tenants", ["slug"])
    op.create_unique_constraint("uq_users_username", "users", ["username"])
    with op.get_context().autocommit_block():
        for name, table, column, unique in REPLACED:
            op.create_index(
                op.f(name),
                table,
                [column],
                unique=unique,
                if_not_exists=True,
                postgresql_concurrently=True,
            )
        for name, table, _ in INDEXES:
            op.drop_index(
                name, table_name=table, if_exists=True, postgresql_concurrently=True
            )
