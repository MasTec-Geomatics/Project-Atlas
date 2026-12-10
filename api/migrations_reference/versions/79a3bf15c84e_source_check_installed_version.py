"""Record the installed version used for a source check.

Revision ID: 79a3bf15c84e
Revises: ab6b5931326c
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "79a3bf15c84e"
down_revision: str | Sequence[str] | None = "ab6b5931326c"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("source_checks", sa.Column("installed_version", sa.Text()), schema="public")


def downgrade() -> None:
    op.drop_column("source_checks", "installed_version", schema="public")
