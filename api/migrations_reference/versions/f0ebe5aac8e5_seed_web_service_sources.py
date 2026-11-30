"""seed web service sources

Revision ID: f0ebe5aac8e5
Revises: 5c2d9e71a0b4
Create Date: 2026-11-27 12:00:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "f0ebe5aac8e5"
down_revision: str | Sequence[str] | None = "5c2d9e71a0b4"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# West, south, east, and north edges of Texas in EPSG:4326, for services with no state field.
TEXAS_ENVELOPE = "-106.65%2C25.83%2C-93.5%2C36.51"
TEXAS_ONLY = (
    f"geometry={TEXAS_ENVELOPE}&geometryType=esriGeometryEnvelope&inSR=4326"
    "&spatialRel=esriSpatialRelIntersects"
)

THREE_DHP = "https://hydro.nationalmap.gov/arcgis/rest/services/3DHP_all/MapServer"
NRHP = (
    "https://mapservices.nps.gov/arcgis/rest/services/cultural_resources/nrhp_locations/MapServer"
)
TWDB_WELLS = (
    "https://services.twdb.texas.gov/arcgis/rest/services/Public/TWDB_Groundwater_database"
    "/FeatureServer"
)
PAD_US = "https://edits.nationalmap.gov/arcgis/rest/services/PAD-US/PAD_US_4_1/MapServer"
TXGIO_PARCELS = (
    "https://feature.geographic.texas.gov/arcgis/rest/services/Parcels"
    "/stratmap_land_parcels_48_most_recent/MapServer"
)

# ArcGIS REST layers that GDAL reads page by page (ESRIJSON). Each query asks only for
# the mapped fields, in object ID order so no feature is skipped or read twice.
SERVICE_SOURCES = [
    {
        "layer": "hydro.flowlines",
        "state": "TX",
        "download_url": (
            f"{THREE_DHP}/50/query?where=1%3D1&{TEXAS_ONLY}"
            "&outFields=id3dhp%2Cgnisidlabel%2Cfeaturetypelabel"
            "&returnZ=false&returnM=false&orderByFields=OBJECTID&f=json"
        ),
        "access_type": "service",
        "format": "ESRIJSON",
        "source_layer": None,
        "field_mapping": {
            "id3dhp": "id3dhp",
            "name": "gnisidlabel",
            "feature_type": "featuretypelabel",
        },
        "keep": None,
        "clip_to_state": True,
    },
    {
        "layer": "hydro.waterbodies",
        "state": "TX",
        "download_url": (
            f"{THREE_DHP}/60/query?where=1%3D1&{TEXAS_ONLY}"
            "&outFields=id3dhp%2Cgnisidlabel%2Cfeaturetypelabel"
            "&returnZ=false&returnM=false&orderByFields=OBJECTID&f=json"
        ),
        "access_type": "service",
        "format": "ESRIJSON",
        "source_layer": None,
        "field_mapping": {
            "id3dhp": "id3dhp",
            "name": "gnisidlabel",
            "feature_type": "featuretypelabel",
        },
        "keep": None,
        "clip_to_state": True,
    },
    {
        "layer": "cultural.nrhp",
        "state": None,
        "download_url": (
            f"{NRHP}/0/query?where=1%3D1&outFields=NRIS_Refnum%2CRESNAME"
            "&orderByFields=OBJECTID&f=json"
        ),
        "access_type": "service",
        "format": "ESRIJSON",
        "source_layer": None,
        "field_mapping": {"ref_number": "NRIS_Refnum", "name": "RESNAME"},
        "keep": None,
        "clip_to_state": True,
    },
    {
        "layer": "utilities.water_wells",
        "state": "TX",
        "download_url": (
            f"{TWDB_WELLS}/0/query?where=1%3D1&outFields=StateWellNumber%2CPrimaryWaterUse"
            "&orderByFields=ObjectId&f=json"
        ),
        "access_type": "service",
        "format": "ESRIJSON",
        "source_layer": None,
        "field_mapping": {
            "state_well_number": "StateWellNumber",
            "well_use": "PrimaryWaterUse",
        },
        "keep": None,
        "clip_to_state": False,
    },
    {
        "layer": "land.protected_areas",
        "state": None,
        "download_url": (
            f"{PAD_US}/0/query?where=State_Nm%3D%27{{state}}%27"
            "&outFields=Unit_Nm%2CMang_Name%2CCategory%2CGAP_Sts"
            "&orderByFields=OBJECTID&f=json"
        ),
        "access_type": "service",
        "format": "ESRIJSON",
        "source_layer": None,
        "field_mapping": {
            "unit_name": "Unit_Nm",
            "manager_name": "Mang_Name",
            "category": "Category",
            "gap_status": "GAP_Sts",
        },
        "keep": {"Category": ["Fee", "Easement", "Designation"]},
        "clip_to_state": False,
    },
    {
        "layer": "land.parcels",
        "state": "TX",
        "download_url": (
            f"{TXGIO_PARCELS}/0/query?where=1%3D1"
            "&outFields=county%2Cprop_id%2Cowner_name%2Csitus_addr"
            "&orderByFields=objectid&f=json"
        ),
        "access_type": "service",
        "format": "ESRIJSON",
        "source_layer": None,
        "field_mapping": {
            "county": "county",
            "prop_id": "prop_id",
            "owner_name": "owner_name",
            "situs_address": "situs_addr",
        },
        "keep": None,
        "clip_to_state": False,
    },
]

sources = sa.table(
    "sources",
    sa.column("layer", sa.Text()),
    sa.column("state", sa.Text()),
    sa.column("download_url", sa.Text()),
    sa.column("access_type", sa.Text()),
    sa.column("format", sa.Text()),
    sa.column("source_layer", sa.Text()),
    sa.column("field_mapping", postgresql.JSONB()),
    sa.column("keep", postgresql.JSONB(none_as_null=True)),
    sa.column("clip_to_state", sa.Boolean()),
    schema="public",
)


def upgrade() -> None:
    """Upgrade schema.

    A layer and state that already has a source, such as one added on the Sources page,
    is left as it is.
    """
    op.execute(
        postgresql.insert(sources)
        .values(SERVICE_SOURCES)
        .on_conflict_do_nothing(constraint="uq_sources_layer")
    )


def downgrade() -> None:
    """Downgrade schema.

    Only the rows this migration added are removed: a source with another link was added
    or changed on the Sources page and is kept.
    """
    for source in SERVICE_SOURCES:
        op.execute(
            sa.delete(sources).where(
                sources.c.layer == source["layer"],
                sources.c.state.is_(None)
                if source["state"] is None
                else sources.c.state == source["state"],
                sources.c.download_url == source["download_url"],
            )
        )
