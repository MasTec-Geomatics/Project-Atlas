"""Add the heavy-load flag to reference sources.

Revision ID: b247a19f06ce
Revises: 7d1e5c0a9b42
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "b247a19f06ce"
down_revision: str | Sequence[str] | None = "7d1e5c0a9b42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Default every source to standard scheduling."""
    op.add_column(
        "sources",
        sa.Column("is_heavy", sa.Boolean(), nullable=False, server_default="false"),
        schema="public",
    )


def downgrade() -> None:
    """Remove the heavy-load flag."""
    op.drop_column("sources", "is_heavy", schema="public")
