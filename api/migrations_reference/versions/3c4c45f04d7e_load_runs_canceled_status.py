"""load runs queued and canceled statuses

Adds ``queued``, for a load waiting its turn, and ``canceled``, for the Cancel button, to
the statuses a load can have.

Revision ID: 3c4c45f04d7e
Revises: 2b65b1608073
Create Date: 2026-12-08 19:38:28.000000

"""

from collections.abc import Sequence

from alembic import op

# revision identifiers, used by Alembic.
revision: str = "3c4c45f04d7e"
down_revision: str | Sequence[str] | None = "2b65b1608073"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.drop_constraint(op.f("ck_load_runs_status"), "load_runs", schema="public", type_="check")
    op.create_check_constraint(
        op.f("ck_load_runs_status"),
        "load_runs",
        "status IN ('queued', 'running', 'succeeded', 'failed', 'canceled')",
        schema="public",
    )


def downgrade() -> None:
    """Downgrade schema. Queued and canceled loads are recorded as failed."""
    op.execute(
        "UPDATE public.load_runs SET status = 'failed' WHERE status IN ('queued', 'canceled')"
    )
    op.drop_constraint(op.f("ck_load_runs_status"), "load_runs", schema="public", type_="check")
    op.create_check_constraint(
        op.f("ck_load_runs_status"),
        "load_runs",
        "status IN ('running', 'succeeded', 'failed')",
        schema="public",
    )
