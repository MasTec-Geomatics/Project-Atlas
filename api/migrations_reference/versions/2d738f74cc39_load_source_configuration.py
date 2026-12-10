"""Record the configuration actually used by successful loads.

Revision ID: 2d738f74cc39
Revises: 41b8ac9e6d30
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "2d738f74cc39"
down_revision: str | Sequence[str] | None = "41b8ac9e6d30"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column("load_runs", sa.Column("source_signature", sa.Text()), schema="public")


def downgrade() -> None:
    op.drop_column("load_runs", "source_signature", schema="public")
