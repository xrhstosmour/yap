"""Check outbox and file values in the database

Only the code checked these, so a script or an admin page could store an
outbox status nothing picks up, or a negative size or count. Each check is
added without reading the table and validated on its own, so no write waits
on the scan. Validation fails, and names the check, if a row breaks it.

Revision ID: 20270102003310939
Revises: 20270102003310914
Create Date: 2027-01-02 00:33:10.939000+00:00

"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "20270102003310939"
down_revision: Union[str, None] = "20270102003310914"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

CHECKS = (
    (
        "ck_outbox_events_status",
        "outbox_events",
        "status IN ('pending', 'published', 'dead')",
    ),
    ("ck_outbox_events_retry_count", "outbox_events", "retry_count >= 0"),
    ("ck_files_size", "files", "size >= 0"),
    ("ck_files_reference_count", "files", "reference_count >= 0"),
)


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for name, table, condition in CHECKS:
            op.execute(f"ALTER TABLE {table} DROP CONSTRAINT IF EXISTS {name}")
            op.execute(
                f"ALTER TABLE {table} ADD CONSTRAINT {name} "
                f"CHECK ({condition}) NOT VALID"
            )
            op.execute(f"ALTER TABLE {table} VALIDATE CONSTRAINT {name}")


def downgrade() -> None:
    for name, table, _ in reversed(CHECKS):
        op.drop_constraint(name, table, type_="check")
