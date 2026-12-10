"""load runs federal only

Records whether a load used only federal sources, so a change check compares its version
with the same sources.

Revision ID: 7d1e5c0a9b42
Revises: ab6b5931326c
Create Date: 2026-12-09 19:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "7d1e5c0a9b42"
down_revision: str | Sequence[str] | None = "ab6b5931326c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema. Every earlier load could use state sources, so it gets ``false``."""
    op.add_column(
        "load_runs",
        sa.Column("federal_only", sa.Boolean(), server_default="false", nullable=False),
        schema="public",
    )


def downgrade() -> None:
    """Downgrade schema.

    This loses which loads were federal-only, and upgrading again doesn't bring it back.
    Save them first (ADR 0018, Downgrading the Schema).
    """
    op.drop_column("load_runs", "federal_only", schema="public")
