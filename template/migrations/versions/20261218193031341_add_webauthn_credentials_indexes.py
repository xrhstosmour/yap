"""Add the `webauthn_credentials` indexes its model declares

`d5e6f7a8b9c0` created the table without the `created_at`, `deleted_at` and
`tenant_id` indexes every `BaseModel` table has, and kept `credential_id`
unique through a named constraint where the model declares a unique index,
so `alembic check` failed in a generated project's CI. The unique index is
built before the constraint is dropped, so `credential_id` stays unique
throughout.

Revision ID: 20261218193031341
Revises: 20261218153507973
Create Date: 2026-12-18 19:30:31.341000+00:00

"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "20261218193031341"
down_revision: Union[str, None] = "20261218153507973"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

TABLE = "webauthn_credentials"
COLUMNS = ("created_at", "deleted_at", "tenant_id")


def upgrade() -> None:
    op.create_index(
        op.f("ix_webauthn_credentials_credential_id"),
        TABLE,
        ["credential_id"],
        unique=True,
    )
    op.drop_constraint("uq_webauthn_credentials_id", TABLE, type_="unique")
    for column in COLUMNS:
        op.create_index(op.f(f"ix_{TABLE}_{column}"), TABLE, [column], unique=False)


def downgrade() -> None:
    for column in COLUMNS:
        op.drop_index(op.f(f"ix_{TABLE}_{column}"), table_name=TABLE)
    op.create_unique_constraint("uq_webauthn_credentials_id", TABLE, ["credential_id"])
    op.drop_index(op.f("ix_webauthn_credentials_credential_id"), table_name=TABLE)
