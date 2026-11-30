"""reference database

The only reference migration. It creates the schemas, the tables Atlas manages, every
source, and the grants. Layer tables and their per-state views are created by loads, not
migrations (ADR 0018).

Revision ID: 2b65b1608073
Revises:
Create Date: 2026-11-30 15:03:48.950243

"""

from collections.abc import Sequence
from typing import Any
from urllib.parse import quote, urlencode

import sqlalchemy as sa
from alembic import op
from geoalchemy2 import Geometry
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateSchema, DropSchema

# Schemas that hold reference layers. Readers and maintainers both use these.
LAYER_SCHEMAS = (
    "boundaries",
    "hydro",
    "cultural",
    "environment",
    "energy",
    "utilities",
    "land",
    "soils",
    "transportation",
    "storage",
)

# Raw source data lands here before the swap (ADR 0018). Maintainers create tables here.
STAGING_SCHEMA = "staging"

PUBLIC_TABLES = ("public.sources", "public.load_runs", "public.source_checks")

CENSUS_TIGER = "https://www2.census.gov/geo/tiger/TIGER2026"
NWI_DOWNLOADS = "https://documentst.ecosphere.fws.gov/wetlands/data/State-Downloads"
USGS_3DHP = (
    "https://prd-tnm.s3.amazonaws.com/StagedProducts/Hydrography/3DHP/Annual/GPKG/"
    "3dhp_all_GPKG_FY26_CONUS_20260112/3dhp_all_CONUS_20260112_GPKG.zip"
)
FEMA = "https://hazards.fema.gov/arcgis/rest/services/public/NFHL/MapServer"
FEMA_NRI = "https://services.arcgis.com/XG15cJAlne2vxtgt/arcgis/rest/services"
EBFE = "https://txgeo.usgs.gov/arcgis/rest/services/FEMA_EBFE/EBFE/MapServer"
TCEQ = "https://gisweb.tceq.texas.gov/arcgis/rest/services/Public/Surface_Water/MapServer"
TWDB_BASE = (
    "https://services.twdb.texas.gov/arcgis/rest/services/Base/BaseLayerQueryService/MapServer"
)
TWDB_PUBLIC = "https://services.twdb.texas.gov/arcgis/rest/services/Public"
TWDB_RESERVOIRS = (
    "https://gis1.twdb.texas.gov/server/rest/services/WSC-SW-WaterAvailability/"
    "TWDB_MajorReservoirs_2026/MapServer"
)
TXDOT = "https://services.arcgis.com/KTcxiTD9dsQw4r7Z/arcgis/rest/services"
TXGIO = "https://feature.geographic.texas.gov/arcgis/rest/services"
TXGIO_GEOLOGY = f"{TXGIO}/Geologic_Database/GeologicDatabaseofTexas_250k/MapServer"
GLO = "https://services1.arcgis.com/YWG34dhJxrbxQWdF/arcgis/rest/services"
THC = "https://gis.thc.texas.gov/arcgis/rest/services/Historical/FeatureServer"
HIFLD = "https://maps.nccs.nasa.gov/mapping/rest/services/hifld_open"
USGS_ENERGY = "https://energy.usgs.gov/arcgis/rest/services/Hosted"
BTS = "https://services.arcgis.com/xOi1kZaI0eWDREZv/ArcGIS/rest/services"
FAA = "https://services6.arcgis.com/ssFJjBXIUyZDrSYZ/arcgis/rest/services"
EPA_ECOREGIONS = (
    "https://gispub.epa.gov/arcgis/rest/services/ORD/USEPA_Ecoregions_Level_III_and_IV/MapServer"
)
EPA_SUPERFUND = "https://services.arcgis.com/cJ9YHowT8TU7DUyn/ArcGIS/rest/services"
USFWS_HABITAT = (
    "https://services.arcgis.com/QVENGdaPbd4LUkLV/arcgis/rest/services/USFWS_Critical_Habitat/"
    "FeatureServer"
)
NRCS_SOILS = "https://SDMDataAccess.sc.egov.usda.gov/Spatial/SDMWGS84Geographic.wfs"
GEOFABRIK_TEXAS = "https://download.geofabrik.de/north-america/us/texas-latest.osm.pbf"
RRC_PIPELINES = "https://mft.rrc.texas.gov/link/c7cbab0c-afe2-4f6f-91ae-e6ed7d3a7ab6"
RRC_WELLS = "https://mft.rrc.texas.gov/link/d551fb20-442e-4b67-84fa-ac3f23ecabb4"
RRC_SURVEY = "https://mft.rrc.texas.gov/link/7bee2b33-4d7c-45a6-b3bc-61215f214c3c"
RRC_BASE = "https://mft.rrc.texas.gov/link/8b375643-f251-40d0-936d-b16f21f38ded"

# Features read at a time from layers whose features are too large for a full page.
SMALL_PAGE = 100

# TWDB's well services fail any query that asks for their date field, so each lists
# every other field.
TWDB_WELL_FIELDS = (
    "ObjectId,WellReportTrackingNumber,WellType,County,WellOwner,WellStreet,WellCity,"
    "WellZipCode,LatitudeDD,LongitudeDD,BoreholeDepthFt,PluggingReportTrackingNumber,"
    "LocationError,WellInfoId,PlugWellInfoId"
)
WELL_REPORT_FIELDS = f"{TWDB_WELL_FIELDS},ProposedUse,InjuriousWaterQuality"


def query(
    layer_url: str, where: str = "1=1", *, fields: str = "*", page_by: str | None = None
) -> str:
    """Return the ArcGIS query link for every feature of a service layer.

    ``{state}`` and ``{fips}`` in ``where`` are kept as they are, for each load to fill in.

    Args:
        layer_url: The service layer, such as ``.../MapServer/9``.
        where: Which features to read.
        fields: Which fields to read, comma-separated. ``*`` reads every field.
        page_by: The layer's id field. When given, features are read ``SMALL_PAGE`` at a
            time in id order, for layers whose features are too large to read in the
            server's usual page size.
    """
    parameters = {"where": where, "outFields": fields, "f": "json"}
    if page_by is not None:
        parameters |= {"orderByFields": page_by, "resultRecordCount": str(SMALL_PAGE)}
    return f"{layer_url}/query?{urlencode(parameters, quote_via=quote, safe='{}')}"


def file_source(layer: str, url: str, format_: str, **options: Any) -> dict[str, Any]:
    """Return a federal file source row. ``options`` sets any other column."""
    return {
        "layer": layer,
        "state": None,
        "download_url": url,
        "access_type": "file",
        "format": format_,
        "source_layer": None,
        "file_name": None,
        "keep": None,
        "clip_to_state": False,
        "is_enabled": True,
        **options,
    }


def service_source(layer: str, url: str, **options: Any) -> dict[str, Any]:
    """Return a federal ArcGIS service source row. ``options`` sets any other column."""
    return file_source(layer, url, "ESRIJSON", access_type="service", **options)


def texas(layer: str, layer_url: str, where: str = "1=1", **query_options: Any) -> dict[str, Any]:
    """Return a Texas ArcGIS service source row. ``query_options`` go to ``query``."""
    return service_source(layer, query(layer_url, where, **query_options), state="TX")


def rrc(layer: str, url: str, file_name: str, source_layer: str) -> dict[str, Any]:
    """Return a Texas RRC share source row, one file per county.

    Args:
        layer: The layer name, such as ``energy.pipelines``.
        url: The RRC share page.
        file_name: Each county's file, such as ``pipeline{county}.zip``.
        source_layer: The shapefile in each file, such as ``pipe{county}l``.
    """
    return file_source(
        layer,
        url,
        "ESRI Shapefile",
        state="TX",
        access_type="share",
        file_name=file_name,
        source_layer=source_layer,
    )


# RRC base map shapefiles, by their code in each county's file, such as ``road`` and
# ``l`` for ``road001l``.
RRC_BASE_LAYERS = (
    ("air", "l"),
    ("cem", "l"),
    ("cem", "p"),
    ("cit", "p"),
    ("cty", "g"),
    ("cty", "k"),
    ("gov", "l"),
    ("rail", "l"),
    ("road", "l"),
    ("subd", "l"),
    ("subd", "Labpt"),
    ("watr", "a"),
    ("watr", "l"),
)


SOURCES = [
    # Boundaries
    file_source(
        "boundaries.states",
        f"{CENSUS_TIGER}/STATE/tl_2026_us_state.zip",
        "ESRI Shapefile",
        keep={"STUSPS": ["{state}"]},
    ),
    file_source(
        "boundaries.counties",
        f"{CENSUS_TIGER}/COUNTY/tl_2026_us_county.zip",
        "ESRI Shapefile",
        keep={"STATEFP": ["{fips}"]},
    ),
    file_source(
        "boundaries.places",
        f"{CENSUS_TIGER}/PLACE/tl_2026_{{fips}}_place.zip",
        "ESRI Shapefile",
    ),
    texas("boundaries.city_limits_txdot", f"{TXDOT}/TxDOT_City_Boundaries/FeatureServer/0"),
    texas(
        "boundaries.city_limits_txgio",
        f"{TXGIO}/City_Boundaries/Texas_City_Boundaries/MapServer/0",
    ),
    # Hydrology and flood
    file_source(
        "hydro.wetlands",
        f"{NWI_DOWNLOADS}/{{state}}_geopackage_wetlands.zip",
        "GPKG",
        source_layer="{state}_Wetlands",
        keep={
            "WETLAND_TYPE": [
                "Freshwater Emergent Wetland",
                "Freshwater Forested/Shrub Wetland",
                "Estuarine and Marine Wetland",
            ]
        },
    ),
    file_source("hydro.flowlines", USGS_3DHP, "GPKG", source_layer="flowline", clip_to_state=True),
    file_source(
        "hydro.waterbodies", USGS_3DHP, "GPKG", source_layer="waterbody", clip_to_state=True
    ),
    service_source("hydro.flood_fema", query(f"{FEMA}/28", "DFIRM_ID LIKE '{fips}%'")),
    texas("hydro.flood_ble", f"{EBFE}/8"),
    texas("hydro.stream_segments", f"{TCEQ}/2"),
    texas("hydro.stream_segment_areas", f"{TCEQ}/1"),
    texas("hydro.assessment_units", f"{TCEQ}/3"),
    texas("hydro.assessment_unit_lines", f"{TCEQ}/4"),
    texas("hydro.water_quality_stations", f"{TCEQ}/0"),
    texas("hydro.major_aquifers", f"{TWDB_BASE}/1"),
    texas("hydro.minor_aquifers", f"{TWDB_BASE}/2"),
    texas("hydro.water_planning_regions", f"{TWDB_BASE}/3"),
    texas("hydro.groundwater_management_areas", f"{TWDB_BASE}/4"),
    texas("hydro.groundwater_districts", f"{TWDB_BASE}/5"),
    texas("hydro.river_basins", f"{TWDB_BASE}/6"),
    texas("hydro.major_reservoirs", f"{TWDB_RESERVOIRS}/0"),
    texas("hydro.edwards_aquifer_zones", f"{TXDOT}/WatersHandbook/FeatureServer/8"),
    service_source("hydro.dams", query(f"{BTS}/NTAD_Dams/FeatureServer/0"), clip_to_state=True),
    # Utilities
    texas("utilities.water_wells", f"{TWDB_PUBLIC}/TWDB_Groundwater_database/FeatureServer/0"),
    texas(
        "utilities.well_reports",
        f"{TWDB_PUBLIC}/WellReports/FeatureServer/0",
        fields=WELL_REPORT_FIELDS,
    ),
    texas(
        "utilities.plugging_reports",
        f"{TWDB_PUBLIC}/PluggingReports/FeatureServer/0",
        fields=TWDB_WELL_FIELDS,
    ),
    # Soils and geology
    file_source(
        "soils.map_units",
        NRCS_SOILS,
        "WFS",
        access_type="service",
        source_layer="mapunitpoly",
        clip_to_state=True,
    ),
    texas("soils.geology_rock_units", f"{TXGIO_GEOLOGY}/9", page_by="objectid"),
    texas("soils.geology_faults", f"{TXGIO_GEOLOGY}/3"),
    texas("soils.geology_unit_names", f"{TWDB_BASE}/11", page_by="ObjectId"),
    service_source(
        "soils.quaternary_faults",
        query(f"{HIFLD}/natural_hazards/MapServer/11"),
        clip_to_state=True,
    ),
    # Environment
    service_source("environment.critical_habitat", query(f"{USFWS_HABITAT}/0"), clip_to_state=True),
    service_source(
        "environment.critical_habitat_proposed", query(f"{USFWS_HABITAT}/2"), clip_to_state=True
    ),
    service_source(
        "environment.superfund_sites",
        query(f"{EPA_SUPERFUND}/FRS_INTERESTS_SEMS_NPL/FeatureServer/0", "STATE_CODE='{state}'"),
    ),
    service_source(
        "environment.risk_index_tracts",
        query(
            f"{FEMA_NRI}/National_Risk_Index_Census_Tracts/FeatureServer/0",
            "STATEABBRV='{state}'",
        ),
    ),
    texas("environment.ecoregions", f"{EPA_ECOREGIONS}/7", "STATE_NAME='Texas'"),
    # Energy
    service_source(
        "energy.transmission_lines_hifld",
        query(f"{HIFLD}/energy/FeatureServer/21"),
        clip_to_state=True,
    ),
    texas("energy.transmission_lines_txdot", f"{TXDOT}/Transmission_Lines/FeatureServer/0"),
    file_source(
        "energy.transmission_lines_osm",
        GEOFABRIK_TEXAS,
        "OSM",
        state="TX",
        source_layer="lines",
        keep={"power": ["line", "minor_line", "cable"]},
    ),
    texas(
        "energy.crez_transmission_lines",
        f"{GLO}/CREZ_Electrical_Transmission_Lines/FeatureServer/0",
    ),
    texas("energy.substations", f"{TXDOT}/Substations/FeatureServer/0"),
    service_source(
        "energy.power_plants", query(f"{HIFLD}/energy/FeatureServer/1"), clip_to_state=True
    ),
    service_source(
        "energy.retail_service_territories",
        query(f"{HIFLD}/energy/FeatureServer/26"),
        clip_to_state=True,
    ),
    service_source(
        "energy.wind_turbines",
        query(f"{USGS_ENERGY}/uswtdbDyn/FeatureServer/0", "t_state='{state}'"),
    ),
    service_source(
        "energy.solar_plants",
        query(f"{USGS_ENERGY}/uspvdbDyn/FeatureServer/0", "p_state='{state}'"),
    ),
    texas("energy.interstate_pipelines", f"{GLO}/Interstate_Pipelines_/FeatureServer/0"),
    texas("energy.pipelines_coastal", f"{GLO}/RRC_Pipelines_Coastal/FeatureServer/8"),
    texas("energy.oilgas_wells_coastal", f"{GLO}/RRC_Wells_Coastal/FeatureServer/11"),
    rrc("energy.pipelines", RRC_PIPELINES, "pipeline{county}.zip", "pipe{county}l"),
    rrc("energy.oilgas_wells", RRC_WELLS, "well{county}.zip", "well{county}s"),
    rrc("energy.oilgas_well_bottoms", RRC_WELLS, "well{county}.zip", "well{county}b"),
    rrc("energy.oilgas_well_paths", RRC_WELLS, "well{county}.zip", "well{county}l"),
    rrc("land.rrc_survey", RRC_SURVEY, "surv{county}.zip", "surv{county}p"),
    rrc("land.rrc_survey_lines", RRC_SURVEY, "surv{county}.zip", "surv{county}l"),
    rrc("land.rrc_survey_abstracts", RRC_SURVEY, "surv{county}.zip", "surv{county}Abspt"),
    rrc("land.rrc_survey_labels", RRC_SURVEY, "surv{county}.zip", "surv{county}Labpt"),
    *(
        rrc(
            f"land.rrc_base_{code}_{kind.lower()}",
            RRC_BASE,
            "Basemap{county}.zip",
            f"{code}{{county}}{kind}",
        )
        for code, kind in RRC_BASE_LAYERS
    ),
    # Transportation and airspace
    texas("transportation.roads", f"{TXDOT}/TxDOT_Roadways/FeatureServer/0"),
    texas(
        "transportation.functional_classification",
        f"{TXDOT}/TxDOT_Functional_Classification/FeatureServer/0",
    ),
    service_source(
        "transportation.railroads",
        query(f"{BTS}/NTAD_North_American_Rail_Network_Lines/FeatureServer/0", "STATEAB='{state}'"),
    ),
    service_source(
        "transportation.special_use_airspace",
        query(f"{FAA}/Special_Use_Airspace/FeatureServer/0"),
        clip_to_state=True,
    ),
    service_source(
        "transportation.military_training_routes",
        query(f"{FAA}/MTRSegment/FeatureServer/0"),
        clip_to_state=True,
    ),
    service_source(
        "transportation.class_airspace",
        query(f"{FAA}/Class_Airspace/FeatureServer/0"),
        clip_to_state=True,
    ),
    service_source(
        "transportation.airports",
        query(f"{FAA}/US_Airport/FeatureServer/0"),
        clip_to_state=True,
    ),
    # Cultural
    texas("cultural.nrhp", f"{THC}/3"),
    texas("cultural.nrhp_districts", f"{THC}/4"),
    texas("cultural.markers", f"{THC}/2"),
    texas("cultural.cemeteries", f"{THC}/5"),
    texas("cultural.cemetery_points_txdot", f"{TXDOT}/Texas_Cemeteries/FeatureServer/0"),
    texas("cultural.cemeteries_txdot", f"{TXDOT}/Texas_Cemetery_Boundaries/FeatureServer/0"),
    texas("cultural.surveyed_resources", f"{THC}/0"),
    texas("cultural.museums", f"{THC}/1"),
    texas("cultural.courthouses", f"{THC}/6"),
    texas("cultural.historic_survey_areas", f"{THC}/21"),
    texas("cultural.historic_trails", f"{THC}/22"),
    texas("cultural.historic_highways", f"{THC}/23"),
    texas("cultural.state_historic_sites", f"{THC}/24"),
    # Land (GLO)
    texas("land.coastal_zone", f"{GLO}/Coastal_Zone/FeatureServer/0"),
    texas("land.psf_lands", f"{GLO}/Permanent_School_Fund_Lands/FeatureServer/0"),
    texas("land.psf_uplands", f"{GLO}/PSF_Uplands/FeatureServer/0"),
    texas("land.state_agency_lands", f"{GLO}/State_Agency_Lands/FeatureServer/0"),
    texas("land.misc_easements", f"{GLO}/Miscellaneous_Easements/FeatureServer/0"),
    texas("land.easement_points", f"{GLO}/GLO_Easements_042020/FeatureServer/0"),
    texas(
        "land.pipeline_easements",
        f"{GLO}/Pipeline_and_Miscellaneous_Easement___GLO/FeatureServer/0",
    ),
    texas("land.oilgas_leases_active", f"{GLO}/Oil_and_Gas_Leases_Active/FeatureServer/0"),
    texas("land.oilgas_leases_inactive", f"{GLO}/Oil_and_Gas_Leases_In_Active/FeatureServer/0"),
    texas("land.oilgas_units_active", f"{GLO}/Oil_and_Gas_Units_Active/FeatureServer/0"),
    texas("land.oilgas_units_inactive", f"{GLO}/Oil_and_Gas_Units_In_Active/FeatureServer/0"),
    texas(
        "land.pooling_agreements",
        f"{GLO}/Active_Oil_and_Gas_Pooling_Agreements/FeatureServer/0",
    ),
    texas("land.hard_minerals", f"{GLO}/Hard_Minerals/FeatureServer/0"),
    texas(
        "land.renewable_energy_leases", f"{GLO}/Renewable_Energy_Leases_(Public)/FeatureServer/3"
    ),
    texas("land.groundwater_leases", f"{GLO}/Groundwater_Leases_(Public)/FeatureServer/0"),
    texas("land.upland_leases", f"{GLO}/Upland_Leases/FeatureServer/0"),
    texas("land.coastal_lease_areas", f"{GLO}/Coastal_Lease_Polygon_Public/FeatureServer/0"),
    texas("land.coastal_lease_points", f"{GLO}/Coastal_Lease_Points/FeatureServer/0"),
    texas("land.submerged_otls", f"{GLO}/Submerged_Original_Texas_Land_Survey/FeatureServer/0"),
    texas("land.submerged_tracts", f"{GLO}/Texas_Submerged_Land_Tracts/FeatureServer/7"),
    texas("land.submerged_tract_lines", f"{GLO}/Texas_Submerged_Land_Tracts/FeatureServer/5"),
    texas("land.submerged_tract_numbers", f"{GLO}/Texas_Submerged_Land_Tracts/FeatureServer/4"),
    texas(
        "land.coastal_boundary_survey", f"{GLO}/Coastal_Boundary_Survey_(Public)/FeatureServer/4"
    ),
    texas("land.critical_erosion_areas", f"{GLO}/Critical_Erosion_Areas/FeatureServer/10"),
]


class XML(sa.types.UserDefinedType[str]):
    """PostgreSQL ``xml``, used by QGIS's ``layer_styles`` table."""

    cache_ok = True

    def get_col_spec(self, **kw: object) -> str:
        """Return the column type."""
        return "XML"


# revision identifiers, used by Alembic.
revision: str = "2b65b1608073"
down_revision: str | Sequence[str] | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Upgrade schema."""
    op.execute("CREATE EXTENSION IF NOT EXISTS postgis")

    for schema in (*LAYER_SCHEMAS, STAGING_SCHEMA):
        op.execute(CreateSchema(schema))

    # Shared QGIS layer styles (ADR 0023). Columns match the table QGIS creates.
    op.create_table(
        "layer_styles",
        sa.Column("id", sa.Integer(), autoincrement=True, nullable=False),
        sa.Column("f_table_catalog", sa.String()),
        sa.Column("f_table_schema", sa.String()),
        sa.Column("f_table_name", sa.String()),
        sa.Column("f_geometry_column", sa.String()),
        sa.Column("stylename", sa.Text()),
        sa.Column("styleqml", XML()),
        sa.Column("stylesld", XML()),
        sa.Column("useasdefault", sa.Boolean()),
        sa.Column("description", sa.Text()),
        sa.Column("owner", sa.String(63), server_default=sa.text("CURRENT_USER")),
        sa.Column("ui", XML()),
        sa.Column("update_time", sa.DateTime(), server_default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("type", sa.String()),
        sa.Column("r_raster_column", sa.String()),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_layer_styles")),
        schema="public",
    )

    op.create_table(
        "load_runs",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("layer", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("stage", sa.Text(), nullable=True),
        sa.Column("progress_done", sa.BigInteger(), nullable=True),
        sa.Column("progress_total", sa.BigInteger(), nullable=True),
        sa.Column("source_version", sa.Text(), nullable=True),
        sa.Column("rows_loaded", sa.Integer(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column(
            "started_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "stage IN ('downloading', 'unzipping', 'copying', 'swapping')",
            name=op.f("ck_load_runs_stage"),
        ),
        sa.CheckConstraint(
            "status IN ('running', 'succeeded', 'failed')", name=op.f("ck_load_runs_status")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_load_runs")),
        schema="public",
    )
    op.create_index(
        "load_runs_layer_state_started_idx",
        "load_runs",
        ["layer", "state", "started_at"],
        unique=False,
        schema="public",
    )
    op.create_table(
        "source_checks",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("layer", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column(
            "checked_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("source_version", sa.Text(), nullable=True),
        sa.Column("update_available", sa.Boolean(), nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_source_checks")),
        schema="public",
    )
    op.create_index(
        op.f("ix_public_source_checks_layer"),
        "source_checks",
        ["layer", "state", "checked_at"],
        unique=False,
        schema="public",
    )
    sources = op.create_table(
        "sources",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("layer", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=True),
        sa.Column("download_url", sa.Text(), nullable=False),
        sa.Column("access_type", sa.Text(), nullable=False),
        sa.Column("format", sa.Text(), nullable=False),
        sa.Column("source_layer", sa.Text(), nullable=True),
        sa.Column("file_name", sa.Text(), nullable=True),
        sa.Column("keep", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
        sa.Column("clip_to_state", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("license", sa.Text(), nullable=True),
        sa.Column("attribution", sa.Text(), nullable=True),
        sa.Column("is_enabled", sa.Boolean(), server_default="true", nullable=False),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "access_type IN ('file', 'service', 'share')", name=op.f("ck_sources_access_type")
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_sources")),
        schema="public",
    )
    op.create_index(
        op.f("ix_public_sources_layer"),
        "sources",
        ["layer", "state"],
        unique=False,
        schema="public",
    )
    op.create_table(
        "raster_assets",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("layer", sa.Text(), nullable=False),
        sa.Column("storage_system", sa.Text(), nullable=False),
        sa.Column("storage_key", sa.Text(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("source_date", sa.Date(), nullable=True),
        sa.Column(
            "loaded_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False
        ),
        sa.Column(
            "footprint",
            Geometry(geometry_type="POLYGON", srid=4326, spatial_index=False),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_raster_assets")),
        sa.UniqueConstraint(
            "storage_system", "storage_key", name=op.f("uq_raster_assets_storage_system")
        ),
        schema="storage",
    )
    op.create_index(
        op.f("ix_storage_raster_assets_state"),
        "raster_assets",
        ["state"],
        unique=False,
        schema="storage",
    )
    op.create_index(
        "raster_assets_footprint_idx",
        "raster_assets",
        ["footprint"],
        unique=False,
        schema="storage",
        postgresql_using="gist",
    )

    op.bulk_insert(sources, SOURCES)

    # Roles are created at server setup (deploy/local/reference-setup.sql, ADR 0019).
    # This migration only grants them access inside the reference database.
    # ALTER DEFAULT PRIVILEGES covers the layer tables and views loads create later.
    for schema in LAYER_SCHEMAS:
        op.execute(f"""
            GRANT USAGE ON SCHEMA {schema} TO reference_reader, reference_maintainer;

            GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO reference_reader;
            GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE
                ON ALL TABLES IN SCHEMA {schema} TO reference_maintainer;

            ALTER DEFAULT PRIVILEGES IN SCHEMA {schema}
                GRANT SELECT ON TABLES TO reference_reader;
            ALTER DEFAULT PRIVILEGES IN SCHEMA {schema}
                GRANT SELECT, INSERT, UPDATE, DELETE, TRUNCATE ON TABLES TO reference_maintainer;
        """)

    op.execute(f"""
        GRANT USAGE ON SCHEMA {STAGING_SCHEMA} TO reference_reader;
        GRANT USAGE, CREATE ON SCHEMA {STAGING_SCHEMA} TO reference_maintainer;
    """)

    for table in PUBLIC_TABLES:
        op.execute(f"""
            GRANT SELECT ON {table} TO reference_reader;
            GRANT SELECT, INSERT, UPDATE, DELETE ON {table} TO reference_maintainer;
        """)

    op.execute("""
        GRANT SELECT ON public.layer_styles TO reference_reader;
        GRANT SELECT, INSERT, UPDATE, DELETE ON public.layer_styles TO reference_maintainer;
        GRANT USAGE ON SEQUENCE public.layer_styles_id_seq TO reference_maintainer;
    """)


def downgrade() -> None:
    """Downgrade schema. Drops every schema, with the layer tables loads created in them."""
    for schema in LAYER_SCHEMAS:
        op.execute(f"""
            ALTER DEFAULT PRIVILEGES IN SCHEMA {schema}
                REVOKE ALL ON TABLES FROM reference_reader, reference_maintainer;
        """)

    for schema in reversed((*LAYER_SCHEMAS, STAGING_SCHEMA)):
        op.execute(DropSchema(schema, cascade=True))

    for table in ("sources", "source_checks", "load_runs", "layer_styles"):
        op.drop_table(table, schema="public")
