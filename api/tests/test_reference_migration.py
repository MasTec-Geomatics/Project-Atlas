"""Tests for the reference migration (ADR 0017)."""

import pytest
from sqlalchemy import Engine, inspect, text
from sqlalchemy.exc import IntegrityError

from tests.migrations import migrate_reference

# The tables Atlas manages. Layer tables are created by loads, not the migration.
TABLES = [
    "public.layer_styles",
    "public.load_runs",
    "public.source_checks",
    "public.sources",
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
    "storage",
    "staging",
]
LAYER_SCHEMAS = [schema for schema in SCHEMAS if schema != "staging"]
LOAD_RUN_STATUSES = ["running", "succeeded", "failed"]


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
        "field_mapping",
        "keep",
        "clip_to_state",
        "license",
        "attribution",
        "is_enabled",
        "updated_at",
    ]


def test_one_federal_source_per_layer(reference_engine: Engine) -> None:
    """A layer can't have two federal sources: the unique key treats empty states as equal."""
    insert = text(
        "INSERT INTO public.sources (layer, download_url, access_type, format, field_mapping) "
        "VALUES ('test.layer', 'https://example.com/a.zip', 'file', 'GPKG', '{}')"
    )
    with reference_engine.connect() as connection:
        connection.execute(insert)
        with pytest.raises(IntegrityError):
            connection.execute(insert)


def test_sources_rejects_unknown_access_type(reference_engine: Engine) -> None:
    """The access_type check constraint allows only file and service."""
    insert = text(
        "INSERT INTO public.sources (layer, download_url, access_type, format, field_mapping) "
        "VALUES ('test.layer', 'https://example.com/a.zip', 'ftp', 'GPKG', '{}')"
    )
    with reference_engine.connect() as connection, pytest.raises(IntegrityError):
        connection.execute(insert)


def test_source_checks_columns(reference_engine: Engine) -> None:
    """public.source_checks has the columns from ADR 0018."""
    columns = inspect(reference_engine).get_columns("source_checks", schema="public")

    assert [column["name"] for column in columns] == [
        "id",
        "layer",
        "state",
        "checked_at",
        "source_version",
        "update_available",
        "error",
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
        connection.execute(
            text("INSERT INTO public.load_runs (layer, state, status) VALUES ('t', 'TX', :s)"),
            {"s": status},
        )
        connection.rollback()


def test_load_runs_rejects_unknown_status(reference_engine: Engine) -> None:
    """The status check constraint rejects a value that isn't allowed."""
    with reference_engine.connect() as connection, pytest.raises(IntegrityError):
        connection.execute(
            text("INSERT INTO public.load_runs (layer, state, status) VALUES ('t', 'TX', 'done')")
        )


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


@pytest.mark.parametrize("schema", [schema for schema in LAYER_SCHEMAS if schema != "storage"])
def test_no_layer_tables(reference_engine: Engine, schema: str) -> None:
    """The migration creates no layer tables. Loads create them.

    Args:
        reference_engine: Engine for the migrated reference test database.
        schema: Layer schema name.
    """
    assert inspect(reference_engine).get_table_names(schema=schema) == []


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


def test_downgrade_and_upgrade(reference_engine: Engine) -> None:
    """Downgrading removes every schema and table; upgrading restores them, with no sources."""
    migrate_reference(reference_engine, "base", upgrade=False)
    inspector = inspect(reference_engine)
    schemas_left = set(SCHEMAS) & set(inspector.get_schema_names())
    sources_left = inspector.has_table("sources", schema="public")
    styles_left = inspector.has_table("layer_styles", schema="public")

    migrate_reference(reference_engine, "head", upgrade=True)
    with reference_engine.connect() as connection:
        sources = connection.scalar(text("SELECT count(*) FROM public.sources"))

    assert schemas_left == set()
    assert not sources_left
    assert not styles_left
    assert sources == 0
