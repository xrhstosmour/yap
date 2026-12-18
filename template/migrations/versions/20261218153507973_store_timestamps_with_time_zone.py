"""Store every timestamp as `timestamptz`

`SQLModel` 0.0.51 maps a `datetime` field to `UTCDateTime`, a `timestamptz`
that refuses a naive value, while these columns were naive `timestamp`
holding UTC. The session time zone is pinned to UTC so the cast reads each
stored value as UTC whatever the server's own setting. With that setting
PostgreSQL 12 and later keep the table files and rebuild only the indexes on
the changed columns.

Revision ID: 20261218153507973
Revises: 20261203160330354
Create Date: 2026-12-18 15:35:07.973000+00:00

"""

from typing import Sequence, Union

from alembic import op


# revision identifiers, used by Alembic.
revision: str = "20261218153507973"
down_revision: Union[str, None] = "20261203160330354"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

COLUMNS = {
    "api_keys": (
        "created_at",
        "updated_at",
        "deleted_at",
        "expires_at",
        "last_used_at",
    ),
    "audit_logs": ("created_at", "updated_at", "deleted_at"),
    "consent_records": ("created_at", "updated_at", "deleted_at"),
    "device_tokens": ("created_at", "updated_at", "deleted_at", "last_seen_at"),
    "feature_flags": ("created_at", "updated_at", "deleted_at"),
    "files": ("created_at", "updated_at", "deleted_at"),
    "graveyard": ("created_at", "updated_at", "deleted_at", "record_deleted_at"),
    "notification_preferences": ("created_at", "updated_at", "deleted_at"),
    "oauth_accounts": ("created_at", "updated_at", "deleted_at"),
    "outbox_events": ("created_at", "updated_at", "deleted_at", "published_at"),
    "tenants": ("created_at", "updated_at", "deleted_at"),
    "totp_recovery_codes": ("created_at", "used_at"),
    "users": ("created_at", "updated_at", "deleted_at", "totp_confirmed_at"),
    "webauthn_credentials": (
        "created_at",
        "updated_at",
        "deleted_at",
        "last_used_at",
    ),
}


def _set_type(column_type: str) -> None:
    op.execute("SET LOCAL TIME ZONE 'UTC'")
    for table, columns in COLUMNS.items():
        changes = ", ".join(
            f"ALTER COLUMN {column} TYPE {column_type}" for column in columns
        )
        op.execute(f"ALTER TABLE {table} {changes}")


def upgrade() -> None:
    _set_type("TIMESTAMP WITH TIME ZONE")


def downgrade() -> None:
    _set_type("TIMESTAMP WITHOUT TIME ZONE")
