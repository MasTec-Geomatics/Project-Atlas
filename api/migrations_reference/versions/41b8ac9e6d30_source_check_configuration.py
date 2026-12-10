"""Bind source checks to the configuration they observed.

Revision ID: 41b8ac9e6d30
Revises: 79a3bf15c84e
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "41b8ac9e6d30"
down_revision: str | Sequence[str] | None = "79a3bf15c84e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("source_checks", sa.Column("source_signature", sa.Text()), schema="public")


def downgrade() -> None:
    op.drop_column("source_checks", "source_signature", schema="public")
