"""Tests for the reference migration (ADR 0017)."""

import pytest
from sqlalchemy import Engine, func, insert, inspect, select, text
from sqlalchemy.exc import IntegrityError

from src.reference.models.public import LoadRun, Source
from tests.migrations import check_reference, migrate_reference

# The tables Atlas manages. Layer tables are created by loads, not the migration.
TABLES = [
    "public.sources",
    "public.load_runs",
    "public.source_checks",
    "public.layer_styles",
    "storage.raster_assets",
]
GIST_INDEXES = ["raster_assets_footprint_idx"]

SCHEMAS = [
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
    "staging",
]
LAYER_SCHEMAS = [schema for schema in SCHEMAS if schema != "staging"]
LOAD_RUN_STATUSES = ["running", "succeeded", "failed"]

# How many sources the migration adds, and how many of them are RRC county shares.
SOURCE_COUNT = 112
RRC_SHARE_COUNT = 21

# The current USGS 3DHP release, the source of flowlines and waterbodies.
USGS_3DHP = (
    "https://prd-tnm.s3.amazonaws.com/StagedProducts/Hydrography/3DHP/Annual/GPKG/"
    "3dhp_all_GPKG_FY26_CONUS_20260112/3dhp_all_CONUS_20260112_GPKG.zip"
)


def test_postgis_extension_exists(reference_engine: Engine) -> None:
    """The migration enables PostGIS."""
    with reference_engine.connect() as connection:
        found = connection.scalar(text("SELECT 1 FROM pg_extension WHERE extname = 'postgis'"))

    assert found == 1


def test_schemas_exist(reference_engine: Engine) -> None:
    """Every reference schema is created."""
    schemas = inspect(reference_engine).get_schema_names()

    assert set(SCHEMAS) <= set(schemas)


@pytest.mark.parametrize("qualified_name", TABLES)
def test_table_exists(reference_engine: Engine, qualified_name: str) -> None:
    """Every table Atlas manages exists.

    Args:
        reference_engine: Engine for the migrated reference test database.
        qualified_name: Table name with its schema, such as ``public.sources``.
    """
    schema, table = qualified_name.split(".")

    assert inspect(reference_engine).has_table(table, schema=schema)


@pytest.mark.parametrize("index_name", GIST_INDEXES)
def test_spatial_index_is_gist(reference_engine: Engine, index_name: str) -> None:
    """Every spatial index exists and uses GiST.

    Args:
        reference_engine: Engine for the migrated reference test database.
        index_name: Index name, such as ``raster_assets_footprint_idx``.
    """
    with reference_engine.connect() as connection:
        definition = connection.scalar(
            text("SELECT indexdef FROM pg_indexes WHERE indexname = :name"),
            {"name": index_name},
        )

    assert definition is not None
    assert "USING gist" in definition


def test_sources_columns(reference_engine: Engine) -> None:
    """public.sources has its columns."""
    columns = inspect(reference_engine).get_columns("sources", schema="public")

    assert [column["name"] for column in columns] == [
        "id",
        "layer",
        "state",
        "download_url",
        "access_type",
        "format",
        "source_layer",
        "file_name",
        "keep",
        "clip_to_state",
        "license",
        "attribution",
        "is_enabled",
        "updated_at",
        "is_heavy",
    ]


def test_many_sources_per_layer_and_state(reference_engine: Engine) -> None:
    """A layer can have several sources for one state, such as one per county."""
    source = insert(Source).values(
        layer="test.layer",
        state="TX",
        download_url="https://example.com/a.zip",
        access_type="file",
        format="GPKG",
    )
    with reference_engine.connect() as connection:
        connection.execute(source)
        connection.execute(source)
        count = connection.scalar(
            select(func.count()).select_from(Source).where(Source.layer == "test.layer")
        )
        connection.rollback()

    assert count == 2


def remigrate(engine: Engine) -> None:
    """Migrate the test database from scratch, so it holds the migration's sources."""
    migrate_reference(engine, "base", upgrade=False)
    migrate_reference(engine, "head", upgrade=True)


def test_every_source_is_added(reference_engine: Engine) -> None:
    """The migration adds every source, all of them on."""
    remigrate(reference_engine)
    with reference_engine.connect() as connection:
        count = connection.scalar(select(func.count()).select_from(Source))
        disabled = connection.scalar(
            select(func.count()).select_from(Source).where(Source.is_enabled.is_(False))
        )

    assert count == SOURCE_COUNT
    assert disabled == 0


def test_boundaries_have_only_federal_sources(reference_engine: Engine) -> None:
    """Boundaries come only from the federal Census files, with no state copies of them.

    The TxDOT and TxGIO city limits held the same cities as ``boundaries.places``.
    """
    remigrate(reference_engine)
    with reference_engine.connect() as connection:
        boundaries = connection.execute(
            select(Source.layer, Source.state)
            .where(Source.layer.startswith("boundaries."))
            .order_by(Source.layer)
        ).all()

    assert boundaries == [
        ("boundaries.counties", None),
        ("boundaries.places", None),
        ("boundaries.states", None),
    ]


def test_rrc_sources_are_county_shares(reference_engine: Engine) -> None:
    """Each RRC source reads one file per county from an RRC share."""
    remigrate(reference_engine)
    with reference_engine.connect() as connection:
        shares = connection.execute(
            select(Source.layer, Source.file_name, Source.source_layer)
            .where(Source.access_type == "share")
            .order_by(Source.layer)
        ).all()

    assert len(shares) == RRC_SHARE_COUNT
    assert ("energy.pipelines", "pipeline{county}.zip", "pipe{county}l") in shares
    assert all(
        file_name is not None and "{county}" in file_name and "{county}" in (layer or "")
        for _, file_name, layer in shares
    )


def test_service_links_keep_their_placeholders(reference_engine: Engine) -> None:
    """``{state}`` and ``{fips}`` stay in service links, for each load to fill in."""
    remigrate(reference_engine)
    with reference_engine.connect() as connection:
        link = connection.scalar(
            select(Source.download_url).where(Source.layer == "hydro.flood_fema")
        )

    assert link == (
        "https://hazards.fema.gov/arcgis/rest/services/public/NFHL/MapServer/28/query?"
        "where=DFIRM_ID%20LIKE%20%27{fips}%25%27&outFields=%2A&f=json"
        "&orderByFields=OBJECTID&resultRecordCount=100"
    )


def test_usgs_hydrography_links_are_current(reference_engine: Engine) -> None:
    """Flowlines and waterbodies come from the current USGS 3DHP release.

    USGS removes older releases, so an old link answers with 404.
    """
    remigrate(reference_engine)
    with reference_engine.connect() as connection:
        links = connection.scalars(
            select(Source.download_url).where(
                Source.layer.in_(["hydro.flowlines", "hydro.waterbodies"])
            )
        ).all()

    assert links == [USGS_3DHP, USGS_3DHP]


def test_usgs_hydrography_reads_the_geopackage_tables(reference_engine: Engine) -> None:
    """Flowlines and waterbodies read the table names the 3DHP GeoPackage really holds."""
    remigrate(reference_engine)
    with reference_engine.connect() as connection:
        layers = connection.execute(
            select(Source.layer, Source.source_layer)
            .where(Source.layer.in_(["hydro.flowlines", "hydro.waterbodies"]))
            .order_by(Source.layer)
        ).all()

    assert [tuple(row) for row in layers] == [
        ("hydro.flowlines", "hydro_3dhp_all_flowline"),
        ("hydro.waterbodies", "hydro_3dhp_all_waterbody"),
    ]


def source_link(engine: Engine, layer: str) -> str | None:
    """Return the link of a layer's first source."""
    with engine.connect() as connection:
        return connection.scalar(
            select(Source.download_url).where(Source.layer == layer).order_by(Source.id)
        )


@pytest.mark.parametrize(
    ("layer", "date_field"),
    [
        ("utilities.well_reports", "DateOfWellCompletion"),
        ("utilities.plugging_reports", "DateOfWellPlugging"),
    ],
)
def test_twdb_well_links_leave_out_their_date(
    reference_engine: Engine, layer: str, date_field: str
) -> None:
    """TWDB's well services fail any query that asks for their date field, so it's left out."""
    remigrate(reference_engine)
    link = source_link(reference_engine, layer) or ""

    assert "outFields=%2A" not in link
    assert "WellReportTrackingNumber" in link
    assert date_field not in link


@pytest.mark.parametrize(
    "layer",
    [
        "soils.geology_rock_units",
        "soils.geology_unit_names",
        "hydro.flood_fema",
        "hydro.flood_ble",
        "environment.critical_habitat",
        "environment.critical_habitat_proposed",
    ],
)
def test_large_polygon_links_ask_for_small_pages(reference_engine: Engine, layer: str) -> None:
    """Large polygon layers time out on a full page, so they're read 100 at a time, in id order.

    One page of 100 is about 6.5 MB of FEMA flood zones, 50 MB of BLE, and 115 MB of
    critical habitat.
    """
    remigrate(reference_engine)
    link = source_link(reference_engine, layer) or ""

    assert "resultRecordCount=100" in link
    assert "orderByFields=" in link


def test_sources_rejects_unknown_access_type(reference_engine: Engine) -> None:
    """The access_type check constraint allows only file, service, and share."""
    source = insert(Source).values(
        layer="test.layer",
        download_url="https://example.com/a.zip",
        access_type="ftp",
        format="GPKG",
    )
    with reference_engine.connect() as connection, pytest.raises(IntegrityError):
        connection.execute(source)


def test_source_checks_columns(reference_engine: Engine) -> None:
    """public.source_checks has the columns from ADR 0018 and the DBML."""
    columns = inspect(reference_engine).get_columns("source_checks", schema="public")

    assert [column["name"] for column in columns] == [
        "id",
        "layer",
        "state",
        "checked_at",
        "source_version",
        "update_available",
        "error",
        "installed_version",
        "source_signature",
    ]


def test_load_runs_started_at_defaults_to_now(reference_engine: Engine) -> None:
    """public.load_runs.started_at defaults to now()."""
    columns = inspect(reference_engine).get_columns("load_runs", schema="public")
    started_at = next(column for column in columns if column["name"] == "started_at")

    assert started_at["default"] == "now()"


def test_load_runs_index(reference_engine: Engine) -> None:
    """public.load_runs has its lookup index."""
    indexes = inspect(reference_engine).get_indexes("load_runs", schema="public")
    by_name = {index["name"]: index["column_names"] for index in indexes}

    assert by_name["load_runs_layer_state_started_idx"] == ["layer", "state", "started_at"]


@pytest.mark.parametrize("status", LOAD_RUN_STATUSES)
def test_load_runs_accepts_valid_status(reference_engine: Engine, status: str) -> None:
    """public.load_runs accepts each allowed status.

    Args:
        reference_engine: Engine for the migrated reference test database.
        status: An allowed status value.
    """
    with reference_engine.connect() as connection:
        connection.execute(insert(LoadRun).values(layer="t", state="TX", status=status))
        connection.rollback()


def test_load_runs_rejects_unknown_status(reference_engine: Engine) -> None:
    """The status check constraint rejects a value that isn't allowed."""
    with reference_engine.connect() as connection, pytest.raises(IntegrityError):
        connection.execute(insert(LoadRun).values(layer="t", state="TX", status="done"))


@pytest.mark.parametrize("role", ["reference_reader", "reference_maintainer"])
@pytest.mark.parametrize("schema", SCHEMAS)
def test_roles_can_use_schemas(reference_engine: Engine, role: str, schema: str) -> None:
    """Both group roles have USAGE on every reference schema.

    Args:
        reference_engine: Engine for the migrated reference test database.
        role: Group role name.
        schema: Reference schema name.
    """
    with reference_engine.connect() as connection:
        allowed = connection.scalar(
            text("SELECT has_schema_privilege(:role, :schema, 'USAGE')"),
            {"role": role, "schema": schema},
        )

    assert allowed


@pytest.mark.parametrize("qualified_name", TABLES)
def test_reader_is_read_only(reference_engine: Engine, qualified_name: str) -> None:
    """reference_reader can SELECT every table but can't change it.

    Args:
        reference_engine: Engine for the migrated reference test database.
        qualified_name: Table name with its schema.
    """
    with reference_engine.connect() as connection:
        can_select = connection.scalar(
            text("SELECT has_table_privilege('reference_reader', :t, 'SELECT')"),
            {"t": qualified_name},
        )
        can_insert = connection.scalar(
            text("SELECT has_table_privilege('reference_reader', :t, 'INSERT')"),
            {"t": qualified_name},
        )

    assert can_select
    assert not can_insert


@pytest.mark.parametrize("qualified_name", TABLES)
def test_maintainer_can_write(reference_engine: Engine, qualified_name: str) -> None:
    """reference_maintainer can SELECT, INSERT, UPDATE, and DELETE every table.

    Args:
        reference_engine: Engine for the migrated reference test database.
        qualified_name: Table name with its schema.
    """
    with reference_engine.connect() as connection:
        allowed = connection.scalar(
            text("SELECT has_table_privilege('reference_maintainer', :t, :p)"),
            {"t": qualified_name, "p": "SELECT, INSERT, UPDATE, DELETE"},
        )

    assert allowed


@pytest.mark.parametrize("schema", LAYER_SCHEMAS)
def test_future_tables_get_grants(reference_engine: Engine, schema: str) -> None:
    """Default privileges give both roles access to tables created later.

    Args:
        reference_engine: Engine for the migrated reference test database.
        schema: Reference schema name.
    """
    table = f"{schema}.future_table_check"
    with reference_engine.connect() as connection:
        connection.execute(text(f"CREATE TABLE {table} (id integer)"))
        reader = connection.scalar(
            text("SELECT has_table_privilege('reference_reader', :t, 'SELECT')"), {"t": table}
        )
        maintainer = connection.scalar(
            text("SELECT has_table_privilege('reference_maintainer', :t, 'INSERT')"),
            {"t": table},
        )
        connection.rollback()

    assert reader
    assert maintainer


def test_models_match_the_migrations(reference_engine: Engine) -> None:
    """Autogenerate finds nothing to change."""
    with reference_engine.connect() as connection:
        check_reference(connection)


def test_downgrade_and_upgrade(reference_engine: Engine) -> None:
    """Downgrading removes every schema; upgrading restores them with every source."""
    migrate_reference(reference_engine, "base", upgrade=False)
    inspector = inspect(reference_engine)
    schemas_left = set(SCHEMAS) & set(inspector.get_schema_names())
    sources_left = inspector.has_table("sources", schema="public")

    migrate_reference(reference_engine, "head", upgrade=True)
    with reference_engine.connect() as connection:
        count = connection.scalar(select(func.count()).select_from(Source))

    assert schemas_left == set()
    assert not sources_left
    assert count == SOURCE_COUNT


def test_retrieval_fingerprint_migration_preserves_verified_rows(clean_engine: Engine) -> None:
    from src.reference.load import find_sources_with_signature
    from src.reference.models.public import SourceCheck

    layer = "hydro.wetlands"
    with clean_engine.begin() as connection:
        connection.execute(
            insert(Source).values(
                layer=layer,
                download_url="https://example.test/map.zip",
                access_type="file",
                format="GPKG",
            )
        )
    _, signature = find_sources_with_signature(clean_engine, layer, "TX")
    with clean_engine.begin() as connection:
        connection.execute(
            insert(LoadRun).values(
                layer=layer,
                state="TX",
                status="succeeded",
                source_signature=signature,
            )
        )
        connection.execute(
            insert(SourceCheck).values(
                layer=layer,
                state="TX",
                update_available=False,
                source_signature="unmatched",
            )
        )
    migrate_reference(clean_engine, "2d738f74cc39", upgrade=False)
    try:
        with clean_engine.connect() as connection:
            assert connection.scalar(select(LoadRun.source_signature)) != signature
    finally:
        migrate_reference(clean_engine, "head", upgrade=True)
    with clean_engine.connect() as connection:
        assert connection.scalar(select(LoadRun.source_signature)) == signature
        assert connection.scalar(select(SourceCheck.source_signature)) == "unmatched"
