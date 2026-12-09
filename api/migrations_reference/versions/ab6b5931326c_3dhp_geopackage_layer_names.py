"""3DHP GeoPackage layer names

Flowlines and waterbodies read the 3DHP GeoPackage by its real table names. The release
names them ``hydro_3dhp_all_flowline`` and ``hydro_3dhp_all_waterbody``, not ``flowline``
and ``waterbody``, so GDAL couldn't find either layer.

Revision ID: ab6b5931326c
Revises: 3c4c45f04d7e
Create Date: 2026-12-08 23:30:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "ab6b5931326c"
down_revision: str | Sequence[str] | None = "3c4c45f04d7e"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Each layer, with its old and new table name in the 3DHP GeoPackage.
RENAMES = (
    ("hydro.flowlines", "flowline", "hydro_3dhp_all_flowline"),
    ("hydro.waterbodies", "waterbody", "hydro_3dhp_all_waterbody"),
)

SET_SOURCE_LAYER = sa.text(
    "UPDATE public.sources SET source_layer = :new, updated_at = now() "
    "WHERE layer = :layer AND source_layer = :old"
)


def upgrade() -> None:
    """Upgrade schema."""
    for layer, old, new in RENAMES:
        op.execute(SET_SOURCE_LAYER.bindparams(layer=layer, old=old, new=new))


def downgrade() -> None:
    """Downgrade schema."""
    for layer, old, new in RENAMES:
        op.execute(SET_SOURCE_LAYER.bindparams(layer=layer, old=new, new=old))
