"""source checks load run

Records which load a change check evaluated, so its result is dropped once the layer is
loaded again for the state.

Revision ID: c84f2e6d1a37
Revises: 7d1e5c0a9b42
Create Date: 2026-12-09 21:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "c84f2e6d1a37"
down_revision: str | Sequence[str] | None = "7d1e5c0a9b42"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema. Earlier checks didn't record their load, so they're no longer shown."""
    op.add_column(
        "source_checks", sa.Column("load_run_id", sa.BigInteger(), nullable=True), schema="public"
    )
    op.create_foreign_key(
        op.f("fk_source_checks_load_run_id_load_runs"),
        "source_checks",
        "load_runs",
        ["load_run_id"],
        ["id"],
        source_schema="public",
        referent_schema="public",
        ondelete="CASCADE",
    )
    op.create_index(
        op.f("ix_public_source_checks_load_run_id"),
        "source_checks",
        ["load_run_id"],
        schema="public",
    )


def downgrade() -> None:
    """Downgrade schema."""
    op.drop_column("source_checks", "load_run_id", schema="public")
