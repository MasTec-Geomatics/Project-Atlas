"""Tests for the reference loader (ADR 0018, ADR 0021).

Each test builds small datasets, zips them like the providers do, and serves them from the
nginx provider server (tests/conftest.py), so the full download, stage, swap, and record
steps run against a real web server and a real PostGIS database, without the internet.
"""

import os
import time
import zipfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from prometheus_client import REGISTRY
from sqlalchemy import (
    Connection,
    Engine,
    Executable,
    TableClause,
    create_engine,
    event,
    func,
    insert,
    inspect,
    select,
    text,
    update,
)
from sqlalchemy import column as sql_column
from sqlalchemy import table as sql_table
from sqlalchemy.exc import DataError, OperationalError

from src.reference import load
from src.reference.load import (
    LoadError,
    LoadsFailedError,
    check_link,
    explain_gdal_error,
    fill,
    plan_loads,
    readable_error,
    run_loads,
)
from src.reference.models.public import LoadRun, Source, SourceCheck
from tests.conftest import Provider
from tests.datasets import COUNTIES, PLACES, STATES, WETLANDS, square, write_zip
from tests.logs import events, find


def add_source(engine: Engine, **values: Any) -> None:
    """Insert one ``public.sources`` row, with a shapefile download by default."""
    row = {"access_type": "file", "format": "ESRI Shapefile", **values}
    with engine.begin() as connection:
        connection.execute(insert(Source).values(**row))


def load_states(engine: Engine, layer: str, states: list[str]) -> None:
    """Load a layer for the given states, the way the load endpoint does."""
    run_loads(engine, [plan_loads(engine, layer, state) for state in states])


def rows(engine: Engine, query: Executable) -> list[tuple[object, ...]]:
    """Run a query and return its rows as tuples."""
    with engine.connect() as connection:
        return [tuple(row) for row in connection.execute(query)]


def loaded_table(name: str, *columns: str) -> TableClause:
    """Return a layer table or view a load created, such as ``boundaries.states_tx``.

    Args:
        name: The table or view, with its schema.
        columns: The columns the test reads.

    Returns:
        The table, for building a query.
    """
    schema, table_name = name.split(".")
    return sql_table(table_name, *map(sql_column, columns), schema=schema)


def add_state_outlines(engine: Engine, base_url: str, folder: Path, states: list[str]) -> None:
    """Load ``boundaries.states`` for the given states from a national state file."""
    write_zip(folder, "tl_2026_us_state", STATES)
    add_source(
        engine,
        layer="boundaries.states",
        download_url=f"{base_url}/tl_2026_us_state.zip",
        keep={"STUSPS": ["{state}"]},
    )
    load_states(engine, "boundaries.states", states)


def test_fill() -> None:
    """``{state}`` and ``{fips}`` are filled in for the state."""
    assert fill("tl_2026_{fips}_place.zip", "TX") == "tl_2026_48_place.zip"
    assert fill("{state}_Wetlands", "LA") == "LA_Wetlands"


def test_load_creates_the_layer_with_every_field(clean_engine: Engine, provider: Provider) -> None:
    """The first load creates the layer table with every provider field, in lowercase."""
    folder, base_url = provider.folder, provider.url
    add_state_outlines(clean_engine, base_url, folder, ["TX"])

    columns = [
        column["name"] for column in inspect(clean_engine).get_columns("states", "boundaries")
    ]
    states = loaded_table("boundaries.states", "state", "stusps", "name", "geom")
    assert columns == ["id", "state", "geom", "statefp", "stusps", "name"]
    assert rows(
        clean_engine,
        select(*states.c["state", "stusps", "name"], func.ST_SRID(states.c.geom)),
    ) == [("TX", "TX", "Texas", 4326)]


def test_load_creates_the_state_view(clean_engine: Engine, provider: Provider) -> None:
    """Each state gets its own view of the layer, holding only its rows."""
    folder, base_url = provider.folder, provider.url
    add_state_outlines(clean_engine, base_url, folder, ["TX", "LA"])

    texas = loaded_table("boundaries.states_tx", "name")
    louisiana = loaded_table("boundaries.states_la", "name")
    assert rows(clean_engine, select(texas.c.name)) == [("Texas",)]
    assert rows(clean_engine, select(louisiana.c.name)) == [("Louisiana",)]


def test_keep_by_fips(clean_engine: Engine, provider: Provider) -> None:
    """``{fips}`` in a keep value keeps the state's counties."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "tl_2026_us_county", COUNTIES)
    add_source(
        clean_engine,
        layer="boundaries.counties",
        download_url=f"{base_url}/tl_2026_us_county.zip",
        keep={"STATEFP": ["{fips}"]},
    )

    load_states(clean_engine, "boundaries.counties", ["TX"])

    counties = loaded_table("boundaries.counties", "state", "geoid", "name")
    assert rows(
        clean_engine,
        select(*counties.c["state", "geoid", "name"]).order_by(counties.c.geoid),
    ) == [("TX", "48201", "Harris"), ("TX", "48453", "Travis")]


def test_link_filled_per_state(clean_engine: Engine, provider: Provider) -> None:
    """``{fips}`` in the link downloads the state's own file."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "tl_2026_48_place", PLACES)
    add_source(
        clean_engine,
        layer="boundaries.places",
        download_url=f"{base_url}/tl_2026_{{fips}}_place.zip",
    )

    load_states(clean_engine, "boundaries.places", ["TX"])

    places = loaded_table("boundaries.places", "state", "geoid", "name")
    assert rows(
        clean_engine,
        select(*places.c["state", "geoid", "name"]).order_by(places.c.geoid),
    ) == [("TX", "4805000", "Austin"), ("TX", "4835000", "Houston")]


def test_state_sources_replace_the_federal_source(clean_engine: Engine, provider: Provider) -> None:
    """A layer's sources for the state are used instead of its federal source."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "texas_places", PLACES[:1])
    add_source(
        clean_engine,
        layer="boundaries.places",
        download_url=f"{base_url}/missing_{{fips}}.zip",
    )
    add_source(
        clean_engine,
        layer="boundaries.places",
        state="TX",
        download_url=f"{base_url}/texas_places.zip",
    )

    load_states(clean_engine, "boundaries.places", ["TX"])

    places = loaded_table("boundaries.places", "name")
    assert rows(clean_engine, select(places.c.name)) == [("Austin",)]


def test_many_sources_for_one_state(clean_engine: Engine, provider: Provider) -> None:
    """Every source a layer has for the state is loaded together, such as one per county."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "travis", [{"NAME": "Austin", "ring": square(-97.75, 30.25)}])
    write_zip(folder, "harris", [{"NAME": "Houston", "ring": square(-95.35, 29.75)}])
    for county in ("travis", "harris"):
        add_source(
            clean_engine,
            layer="energy.pipelines",
            state="TX",
            download_url=f"{base_url}/{county}.zip",
        )

    load_states(clean_engine, "energy.pipelines", ["TX"])

    pipelines = loaded_table("energy.pipelines", "name")
    assert rows(clean_engine, select(pipelines.c.name).order_by(pipelines.c.name)) == [
        ("Austin",),
        ("Houston",),
    ]
    assert rows(clean_engine, select(func.count()).select_from(LoadRun)) == [(1,)]


def test_new_field_becomes_a_column(clean_engine: Engine, provider: Provider) -> None:
    """A field the provider adds becomes a new column, and no column is ever dropped."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "places", [{"NAME": "Austin", "OLD": "a", "ring": square(-97.75, 30.25)}])
    add_source(clean_engine, layer="boundaries.places", download_url=f"{base_url}/places.zip")
    load_states(clean_engine, "boundaries.places", ["TX"])

    write_zip(folder, "places", [{"NAME": "Austin", "NEW": "b", "ring": square(-97.75, 30.25)}])
    load_states(clean_engine, "boundaries.places", ["TX"])

    places = loaded_table("boundaries.places", "name", "old", "new")
    places_tx = loaded_table("boundaries.places_tx", "name", "old", "new")
    assert rows(clean_engine, select(*places.c["name", "old", "new"])) == [("Austin", None, "b")]
    assert rows(clean_engine, select(*places_tx.c["name", "old", "new"])) == [
        ("Austin", None, "b"),
    ]


def test_provider_state_field_is_kept(clean_engine: Engine, provider: Provider) -> None:
    """A provider field named like a layer column is kept as ``source_<name>``."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "sites", [{"STATE": "Texas", "ID": "7", "ring": square(-97.75, 30.25)}])
    add_source(clean_engine, layer="hydro.dams", download_url=f"{base_url}/sites.zip")

    load_states(clean_engine, "hydro.dams", ["TX"])

    dams = loaded_table("hydro.dams", "state", "source_state", "source_id")
    assert rows(clean_engine, select(*dams.c["state", "source_state", "source_id"])) == [
        ("TX", "Texas", "7"),
    ]


def test_geopackage_layer_and_keep(clean_engine: Engine, provider: Provider) -> None:
    """The ``{state}`` layer inside a GeoPackage is loaded, keeping only listed values."""
    folder, base_url = provider.folder, provider.url
    write_zip(
        folder,
        "TX_geopackage_wetlands",
        WETLANDS,
        gdal_format="GPKG",
        layer_name="TX_Wetlands",
    )
    add_source(
        clean_engine,
        layer="hydro.wetlands",
        download_url=f"{base_url}/{{state}}_geopackage_wetlands.zip",
        format="GPKG",
        source_layer="{state}_Wetlands",
        keep={"WETLAND_TYPE": ["Freshwater Emergent Wetland"]},
    )

    load_states(clean_engine, "hydro.wetlands", ["TX"])

    wetlands = loaded_table("hydro.wetlands", "state", "attribute", "wetland_type")
    assert rows(
        clean_engine,
        select(*wetlands.c["state", "attribute", "wetland_type"]),
    ) == [("TX", "PEM1C", "Freshwater Emergent Wetland")]


def test_clip_to_state(clean_engine: Engine, provider: Provider) -> None:
    """With ``clip_to_state``, a shape crossing the state line keeps only its part inside."""
    folder, base_url = provider.folder, provider.url
    add_state_outlines(clean_engine, base_url, folder, ["TX"])
    crossing = [{"GEOID": "1", "NAME": "Across", "ring": square(-97.5, 31.5, 1.0)}]
    write_zip(folder, "crossing", crossing)
    add_source(
        clean_engine,
        layer="boundaries.places",
        download_url=f"{base_url}/crossing.zip",
        clip_to_state=True,
    )

    load_states(clean_engine, "boundaries.places", ["TX"])

    places = loaded_table("boundaries.places", "geom")
    [(area,)] = rows(clean_engine, select(func.ST_Area(places.c.geom)))
    assert area == pytest.approx(0.25, rel=1e-3)


def test_clip_needs_the_state_outline(clean_engine: Engine, provider: Provider) -> None:
    """A clipped load fails when the state's outline isn't loaded."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "tl_2026_48_place", PLACES)
    add_source(
        clean_engine,
        layer="boundaries.places",
        download_url=f"{base_url}/tl_2026_{{fips}}_place.zip",
        clip_to_state=True,
    )

    with pytest.raises(LoadError, match=r"Load boundaries\.states for TX first"):
        load_states(clean_engine, "boundaries.places", ["TX"])


def test_one_download_for_states_sharing_a_file(clean_engine: Engine, provider: Provider) -> None:
    """Two states from the same national file are loaded from a single download."""
    write_zip(provider.folder, "tl_2026_us_state", STATES)
    add_source(
        clean_engine,
        layer="boundaries.states",
        download_url=f"{provider.url}/tl_2026_us_state.zip",
        keep={"STUSPS": ["{state}"]},
    )

    load_states(clean_engine, "boundaries.states", ["TX", "LA"])

    assert len(provider.requests("tl_2026_us_state.zip")) == 1
    states = loaded_table("boundaries.states", "state", "name")
    assert rows(clean_engine, select(*states.c["state", "name"]).order_by(states.c.state)) == [
        ("LA", "Louisiana"),
        ("TX", "Texas"),
    ]
    assert rows(
        clean_engine,
        select(LoadRun.state, LoadRun.status).order_by(LoadRun.state),
    ) == [("LA", "succeeded"), ("TX", "succeeded")]


def test_decimal_fields_take_any_size(clean_engine: Engine, provider: Provider) -> None:
    """Decimal fields are stored as plain numbers, so a value wider than declared still loads.

    Providers declare decimal fields with a width, such as 24 digits with 15 after the
    point, and some send values wider than that.
    """
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "wetlands", WETLANDS)
    add_source(clean_engine, layer="hydro.wetlands", download_url=f"{base_url}/wetlands.zip")

    load_states(clean_engine, "hydro.wetlands", ["TX"])

    [acres] = [
        column
        for column in inspect(clean_engine).get_columns("wetlands", "hydro")
        if column["name"] == "acres"
    ]
    assert acres["type"].python_type is float


def test_measured_geometry_loads_flat(clean_engine: Engine, provider: Provider) -> None:
    """Geometry with measure (M) or height (Z) values is loaded with only X and Y.

    Layer tables hold flat geometry, and some providers' files carry M values.
    """
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "wetlands", WETLANDS, measured=True)
    add_source(clean_engine, layer="hydro.wetlands", download_url=f"{base_url}/wetlands.zip")

    load_states(clean_engine, "hydro.wetlands", ["TX"])

    with clean_engine.connect() as connection:
        dimensions = connection.scalars(
            select(func.ST_NDims(sql_column("geom"))).select_from(
                sql_table("wetlands", sql_column("geom"), schema="hydro")
            )
        ).all()
    assert dimensions == [2, 2]


def test_service_requests_are_retried(provider: Provider, monkeypatch: pytest.MonkeyPatch) -> None:
    """GDAL asks again when the provider's server answers with a temporary error.

    The server that's down answers every request 503, so GDAL asks once, then once more
    for each retry, before it gives up.
    """
    # One second between retries instead of ten, so the test doesn't wait half a minute.
    monkeypatch.setattr(load, "HTTP_RETRY_DELAY", "1")
    write_zip(provider.folder, "tl_2026_us_state", STATES)

    with pytest.raises(LoadError):
        load.run_gdal(
            "ogrinfo", ["-so", f"/vsizip/vsicurl/{provider.unavailable_url}/tl_2026_us_state.zip"]
        )

    assert len(provider.requests("tl_2026_us_state.zip")) == int(load.HTTP_RETRIES) + 1


def test_failed_download_fails_the_load(clean_engine: Engine, provider: Provider) -> None:
    """A download that fails records the load as failed."""
    base_url = provider.url
    add_source(clean_engine, layer="boundaries.states", download_url=f"{base_url}/missing.zip")

    with pytest.raises(LoadError, match="404"):
        load_states(clean_engine, "boundaries.states", ["TX"])

    assert rows(clean_engine, select(LoadRun.state, LoadRun.status)) == [
        ("TX", "failed"),
    ]


def test_failed_load_does_not_stop_the_others(clean_engine: Engine, provider: Provider) -> None:
    """A load that fails is recorded, and the loads after it still run."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "tl_2026_us_state", STATES)
    add_source(clean_engine, layer="hydro.wetlands", download_url=f"{base_url}/missing.zip")
    add_source(
        clean_engine,
        layer="boundaries.states",
        download_url=f"{base_url}/tl_2026_us_state.zip",
        keep={"STUSPS": ["{state}"]},
    )

    with pytest.raises(LoadError, match=r"hydro\.wetlands in TX failed"):
        run_loads(
            clean_engine,
            [
                plan_loads(clean_engine, "hydro.wetlands", "TX"),
                plan_loads(clean_engine, "boundaries.states", "TX"),
            ],
        )

    assert rows(
        clean_engine,
        select(LoadRun.layer, LoadRun.status).order_by(LoadRun.layer),
    ) == [("boundaries.states", "succeeded"), ("hydro.wetlands", "failed")]


def test_missing_keep_field_leaves_the_layer_alone(
    clean_engine: Engine,
    provider: Provider,
) -> None:
    """A keep field missing from the source fails the load without touching the layer."""
    folder, base_url = provider.folder, provider.url
    add_state_outlines(clean_engine, base_url, folder, ["TX"])
    with clean_engine.begin() as connection:
        connection.execute(
            update(Source)
            .where(Source.layer == "boundaries.states")
            .values(keep={"USPS": ["{state}"]})
        )

    with pytest.raises(LoadError, match="usps"):
        load_states(clean_engine, "boundaries.states", ["TX"])

    states = loaded_table("boundaries.states", "name")
    assert rows(clean_engine, select(states.c.name)) == [("Texas",)]


def test_empty_outline_replacement_preserves_live_outline(
    clean_engine: Engine, provider: Provider
) -> None:
    add_state_outlines(clean_engine, provider.url, provider.folder, ["TX"])
    with clean_engine.begin() as connection:
        connection.execute(
            update(Source)
            .where(Source.layer == "boundaries.states")
            .values(keep={"STUSPS": ["no-match"]})
        )

    with pytest.raises(LoadError, match="replacement outline for TX"):
        load_states(clean_engine, "boundaries.states", ["TX"])

    for name in ("boundaries.states", "boundaries.states_tx"):
        outline = loaded_table(name, "name")
        assert rows(clean_engine, select(outline.c.name)) == [("Texas",)]
    assert rows(clean_engine, select(LoadRun.status).order_by(LoadRun.id)) == [
        ("succeeded",),
        ("failed",),
    ]


def test_no_source(clean_engine: Engine) -> None:
    """A layer with no enabled source for the state can't be planned."""
    with pytest.raises(LoadError, match=r"No enabled source for hydro\.wetlands in TX"):
        plan_loads(clean_engine, "hydro.wetlands", "TX")


def test_check_link_lists_layers_and_fields(provider: Provider) -> None:
    """Checking a link reports its format, layers, and fields."""
    folder, base_url = provider.folder, provider.url
    write_zip(
        folder, "TX_geopackage_wetlands", WETLANDS, gdal_format="GPKG", layer_name="TX_Wetlands"
    )

    checked = check_link(
        "hydro.wetlands",
        "TX",
        f"{base_url}/{{state}}_geopackage_wetlands.zip",
        "file",
        "GPKG",
    )

    assert checked.format == "GPKG"
    assert [(item.name, item.fields) for item in checked.layers] == [
        ("TX_Wetlands", ["ATTRIBUTE", "WETLAND_TYPE", "ACRES"]),
    ]


def kept_downloads() -> list[Path]:
    """The files in the kept downloads folder."""
    if not load.DOWNLOADS_DIR.exists():
        return []
    return sorted(load.DOWNLOADS_DIR.iterdir())


def test_load_uses_the_checked_download(clean_engine: Engine, provider: Provider) -> None:
    """A load uses the file Check link downloaded instead of downloading it again."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "tl_2026_us_state", STATES)
    url = f"{base_url}/tl_2026_us_state.zip"
    add_source(
        clean_engine,
        layer="boundaries.states",
        download_url=url,
        keep={"STUSPS": ["{state}"]},
    )
    check_link("boundaries.states", "TX", url, "file", "ESRI Shapefile")
    (folder / "tl_2026_us_state.zip").unlink()

    load_states(clean_engine, "boundaries.states", ["TX"])

    states = loaded_table("boundaries.states", "name")
    assert rows(clean_engine, select(states.c.name)) == [("Texas",)]


def test_load_deletes_the_download_after_the_swap(
    clean_engine: Engine,
    provider: Provider,
) -> None:
    """Once every load that uses a file is swapped in, the kept download is deleted."""
    folder, base_url = provider.folder, provider.url
    url = f"{base_url}/tl_2026_us_state.zip"
    write_zip(folder, "tl_2026_us_state", STATES)
    check_link("boundaries.states", "TX", url, "file", "ESRI Shapefile")
    assert kept_downloads()

    add_state_outlines(clean_engine, base_url, folder, ["TX", "LA"])

    assert kept_downloads() == []


def test_failed_load_keeps_the_download(clean_engine: Engine, provider: Provider) -> None:
    """A failed load keeps the download, and the next load uses it."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "tl_2026_us_state", STATES)
    add_source(
        clean_engine,
        layer="boundaries.states",
        download_url=f"{base_url}/tl_2026_us_state.zip",
        keep={"USPS": ["{state}"]},
    )
    with pytest.raises(LoadError, match="usps"):
        load_states(clean_engine, "boundaries.states", ["TX"])
    assert kept_downloads()

    (folder / "tl_2026_us_state.zip").unlink()
    with clean_engine.begin() as connection:
        connection.execute(
            update(Source)
            .where(Source.layer == "boundaries.states")
            .values(keep={"STUSPS": ["{state}"]})
        )
    load_states(clean_engine, "boundaries.states", ["TX"])

    states = loaded_table("boundaries.states", "name")
    assert rows(clean_engine, select(states.c.name)) == [("Texas",)]
    assert kept_downloads() == []


def test_one_layer_loads_two_states_at_once(clean_engine: Engine, provider: Provider) -> None:
    """Two states of a new layer, loaded in one run from one download, both land."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "tl_2026_us_county", COUNTIES)
    add_source(
        clean_engine,
        layer="boundaries.counties",
        download_url=f"{base_url}/tl_2026_us_county.zip",
        keep={"STATEFP": ["{fips}"]},
    )

    load_states(clean_engine, "boundaries.counties", ["TX", "LA"])

    counties = loaded_table("boundaries.counties", "state", "name")
    assert rows(
        clean_engine, select(counties.c.state, counties.c.name).order_by(counties.c.name)
    ) == [
        ("LA", "East Baton Rouge"),
        ("TX", "Harris"),
        ("TX", "Travis"),
    ]
    assert kept_downloads() == []


def test_shared_download_is_kept_when_one_of_its_loads_fails(
    clean_engine: Engine, provider: Provider
) -> None:
    """A download two loads share is kept when one of them fails, for the next load."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "tl_2026_us_state", STATES)
    url = f"{base_url}/tl_2026_us_state.zip"
    add_source(
        clean_engine, layer="boundaries.states", download_url=url, keep={"STUSPS": ["{state}"]}
    )
    add_source(
        clean_engine, layer="boundaries.counties", download_url=url, keep={"USPS": ["{state}"]}
    )

    with pytest.raises(LoadsFailedError) as raised:
        run_loads(
            clean_engine,
            [
                plan_loads(clean_engine, "boundaries.states", "TX"),
                plan_loads(clean_engine, "boundaries.counties", "TX"),
            ],
        )

    assert raised.value.failed == ["boundaries.counties:TX"]
    assert kept_downloads()


@contextmanager
def database_refuses(engine: Engine, table: str, statement: str, when: str) -> Iterator[None]:
    """Make the database reject a write to a table, the way a failed one would.

    A trigger raises an error inside PostgreSQL, so the code gets a real database error
    back from its write.

    Args:
        engine: Engine for the test reference database.
        table: The table, such as ``public.load_runs``.
        statement: ``INSERT`` or ``UPDATE``.
        when: The condition on the new row, such as ``NEW.status = 'failed'``.
    """
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE FUNCTION public.refuse_load_run() RETURNS trigger LANGUAGE plpgsql AS "
                "$$ BEGIN RAISE EXCEPTION 'the database refused this write'; END $$"
            )
        )
        connection.execute(
            text(
                f"CREATE TRIGGER refuse_load_run BEFORE {statement} ON {table} "
                f"FOR EACH ROW WHEN ({when}) EXECUTE FUNCTION public.refuse_load_run()"
            )
        )
    try:
        yield
    finally:
        with engine.begin() as connection:
            connection.execute(text(f"DROP TRIGGER refuse_load_run ON {table}"))
            connection.execute(text("DROP FUNCTION public.refuse_load_run()"))


def test_finished_load_keeps_its_outcome(clean_engine: Engine, provider: Provider) -> None:
    """A failure recorded after the success committed doesn't replace it."""
    add_state_outlines(clean_engine, provider.url, provider.folder, ["TX"])
    outcome = select(LoadRun.status, LoadRun.rows_loaded, LoadRun.error)
    [run_id] = rows(clean_engine, select(LoadRun.id))[0]
    assert isinstance(run_id, int)

    load.finish_run(clean_engine, run_id, status="failed", error="lost the connection")

    assert rows(clean_engine, outcome) == [("succeeded", 1, None)]


def test_load_ended_by_another_api_does_not_swap(clean_engine: Engine, provider: Provider) -> None:
    """A load another API process recorded as failed keeps the old rows and stays failed."""
    add_state_outlines(clean_engine, provider.url, provider.folder, ["TX"])
    states = loaded_table("boundaries.states", "name")
    with clean_engine.begin() as connection:
        connection.execute(update(states).values(name="Previously loaded Texas"))
    ended: list[int] = []

    def other_api_starts(*args: Any) -> None:
        """Fail the load right before it records that it's swapping."""
        if not ended and "UPDATE public.load_runs" in args[2] and "swapping" in str(args[3]):
            ended.append(0)
            ended.append(load.fail_interrupted_runs(clean_engine))

    event.listen(clean_engine, "before_cursor_execute", other_api_starts)
    try:
        with pytest.raises(LoadsFailedError, match="changed before the replacement data"):
            load_states(clean_engine, "boundaries.states", ["TX"])
    finally:
        event.remove(clean_engine, "before_cursor_execute", other_api_starts)

    assert ended == [0, 1]
    assert rows(clean_engine, select(states.c.name)) == [("Previously loaded Texas",)]
    runs = select(LoadRun.status, LoadRun.stage, LoadRun.error).order_by(LoadRun.id)
    assert rows(clean_engine, runs) == [
        ("succeeded", None, None),
        ("failed", None, "The API restarted during this load."),
    ]


def test_refused_failure_record_leaves_a_running_load_unverified(
    clean_engine: Engine, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    add_source(clean_engine, layer="boundaries.states", download_url=f"{provider.url}/missing.zip")

    with (
        database_refuses(clean_engine, "public.load_runs", "UPDATE", "NEW.status = 'failed'"),
        pytest.raises(load.LoadOutcomeUnknownError, match="could not be verified"),
    ):
        load_states(clean_engine, "boundaries.states", ["TX"])

    assert "load_failed" not in events(caplog)
    unknown = find(caplog, "load_outcome_unknown")
    assert (unknown["layer"], unknown["state"], unknown["observed_status"]) == (
        "boundaries.states",
        "TX",
        "running",
    )
    assert unknown["original_error"]["http_status"] == 404
    assert unknown["recording_error"]["error_category"] == "database_processing_failure"


def test_reconciliation_stays_unknown_while_success_can_still_commit(
    clean_engine: Engine, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    with clean_engine.begin() as connection:
        run_id = connection.execute(
            insert(LoadRun)
            .values(layer="boundaries.states", state="TX", status="running")
            .returning(LoadRun.id)
        ).scalar_one()

    def try_record_failure(
        engine: Engine, run_id: int, *, status: str, error: str | None = None
    ) -> None:
        with engine.begin() as connection:
            connection.execute(text("SET LOCAL lock_timeout = '50ms'"))
            load.finalize_run(connection, run_id, status=status, error=error)

    monkeypatch.setattr(load, "finish_run", try_record_failure)
    with clean_engine.begin() as pending:
        load.finalize_run(pending, run_id, status="succeeded")
        with pytest.raises(load.LoadOutcomeUnknownError):
            load.reconcile_failed_run(
                clean_engine,
                run_id,
                RuntimeError("lost reply"),
                load.log.bind(run_id=run_id),
                "load_failed",
            )

    assert "load_failed" not in events(caplog)
    unknown = find(caplog, "load_outcome_unknown")
    assert unknown["observed_status"] == "running"
    assert unknown["recording_error"]["sqlstate"] == "55P03"
    assert rows(clean_engine, select(LoadRun.status).where(LoadRun.id == run_id)) == [
        ("succeeded",)
    ]


def test_failed_success_record_rolls_back_the_swap(
    clean_engine: Engine, provider: Provider
) -> None:
    """If writing success fails, the old rows and their view survive the failed load."""
    add_state_outlines(clean_engine, provider.url, provider.folder, ["TX"])
    states = loaded_table("boundaries.states", "name")
    view = loaded_table("boundaries.states_tx", "name")
    with clean_engine.begin() as connection:
        connection.execute(update(states).values(name="Previously loaded Texas"))

    with (
        database_refuses(clean_engine, "public.load_runs", "UPDATE", "NEW.status = 'succeeded'"),
        pytest.raises(LoadsFailedError),
    ):
        load_states(clean_engine, "boundaries.states", ["TX"])

    assert rows(clean_engine, select(states.c.name)) == [("Previously loaded Texas",)]
    assert rows(clean_engine, select(view.c.name)) == [("Previously loaded Texas",)]
    assert rows(clean_engine, select(LoadRun.status).order_by(LoadRun.id)) == [
        ("succeeded",),
        ("failed",),
    ]
    assert inspect(clean_engine).get_table_names(schema="staging") == []


def test_swap_deadline_bounds_the_advisory_lock_wait(clean_engine: Engine) -> None:
    layer = "boundaries.states"
    applied: list[tuple[str, str]] = []
    with clean_engine.begin() as holder:
        holder.execute(select(func.pg_advisory_xact_lock(func.hashtext(layer))))
        with clean_engine.connect() as waiter:
            waiter.execute(text("SET LOCAL statement_timeout = '2s'"))

            def inspect_timeout(connection, _cursor, statement, _params, _context, _many):
                if "pg_advisory_xact_lock" in statement:
                    applied.append(
                        tuple(
                            connection.execute(
                                text(
                                    "SELECT current_setting('lock_timeout'), "
                                    "current_setting('statement_timeout')"
                                )
                            ).one()
                        )
                    )

            event.listen(waiter, "before_cursor_execute", inspect_timeout)
            token = load.LOAD_DEADLINE.set(time.monotonic() + 0.5)
            try:
                with pytest.raises(load.LoadDeadlineError):
                    load.swap(waiter, layer, "TX", [])
            finally:
                load.LOAD_DEADLINE.reset(token)

    assert len(applied) == 1
    lock, statement = applied[0]
    assert lock == statement
    assert lock.endswith("ms")
    assert 0 < int(lock[:-2]) <= 500
    assert not inspect(clean_engine).has_table("states", schema="boundaries")


def test_progress_recovers_after_database_disconnect(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A failed progress update leaves the copy running, and a later update can succeed."""
    engine = create_engine("postgresql+psycopg://unused/db")
    attempts: list[int | None] = []

    def record(
        database: Engine, run_ids: list[int], stage: str, done: int | None, total: int | None
    ) -> None:
        assert (database, run_ids, stage, total) == (engine, [74], "copying", 100)
        attempts.append(done)
        if done != 30:
            raise OperationalError(None, None, Exception("SSL EOF"), connection_invalidated=True)

    monkeypatch.setattr(load, "record_progress", record)
    run = load.LayerRun(engine, 74)
    for done in (10, 20, 30):
        run.record("copying", done, 100)

    assert attempts == [10, 20, 30]
    assert events(caplog).count("load_progress_unavailable") == 1
    assert not run.progress_unavailable


def test_load_that_cannot_start_is_logged(
    clean_engine: Engine, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    """A load whose run can't be recorded in ``load_runs`` is logged with its layer and state."""
    write_zip(provider.folder, "tl_2026_us_state", STATES)
    add_source(
        clean_engine,
        layer="boundaries.states",
        download_url=f"{provider.url}/tl_2026_us_state.zip",
        keep={"STUSPS": ["{state}"]},
    )

    with (
        database_refuses(clean_engine, "public.load_runs", "INSERT", "true"),
        pytest.raises(LoadError, match=r"boundaries\.states in TX failed"),
    ):
        load_states(clean_engine, "boundaries.states", ["TX"])

    not_started = find(caplog, "load_not_started")
    assert (not_started["layer"], not_started["state"], not_started["error_category"]) == (
        "boundaries.states",
        "TX",
        "database_processing_failure",
    )
    assert not_started["sqlstate"] == "P0001"
    assert "exc_info" not in not_started


def test_failed_loads_are_listed(clean_engine: Engine, provider: Provider) -> None:
    """The error after a run lists only the layer and state pairs that failed."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "tl_2026_us_state", STATES)
    add_source(clean_engine, layer="hydro.wetlands", download_url=f"{base_url}/missing.zip")
    add_source(
        clean_engine,
        layer="boundaries.states",
        download_url=f"{base_url}/tl_2026_us_state.zip",
        keep={"STUSPS": ["{state}"]},
    )

    with pytest.raises(LoadsFailedError) as raised:
        run_loads(
            clean_engine,
            [
                plan_loads(clean_engine, "boundaries.states", "TX"),
                plan_loads(clean_engine, "hydro.wetlands", "TX"),
            ],
        )

    assert raised.value.failed == ["hydro.wetlands:TX"]


def current_run(engine: Engine) -> list[tuple[object, ...]]:
    """The status, stage, and stage progress of every ``public.load_runs`` row."""
    return rows(
        engine,
        select(LoadRun.status, LoadRun.stage, LoadRun.progress_done, LoadRun.progress_total),
    )


def unzipped_size(archive: Path) -> int:
    """The total size of the files inside a zip, once unzipped."""
    with zipfile.ZipFile(archive) as opened:
        return sum(member.file_size for member in opened.infolist())


def stage_order(stages: Sequence[object]) -> list[object]:
    """The stages in the order they came, each listed once per run of repeats."""
    return [stage for index, stage in enumerate(stages) if index == 0 or stages[index - 1] != stage]


@contextmanager
def load_run_writes(engine: Engine) -> Iterator[list[tuple[object, ...]]]:
    """Copy every write to ``public.load_runs`` into a table, in order, as the database sees it.

    Args:
        engine: Engine for the test reference database.

    Yields:
        A list that's filled, when the block ends, with the status, stage, and stage
        progress of each write.
    """
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE public.load_run_writes (id bigserial PRIMARY KEY, status text, "
                "stage text, progress_done bigint, progress_total bigint)"
            )
        )
        connection.execute(
            text(
                "CREATE FUNCTION public.copy_load_run_write() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN INSERT INTO public.load_run_writes "
                "(status, stage, progress_done, progress_total) VALUES "
                "(NEW.status, NEW.stage, NEW.progress_done, NEW.progress_total); "
                "RETURN NEW; END $$"
            )
        )
        connection.execute(
            text(
                "CREATE TRIGGER copy_load_run_write AFTER INSERT OR UPDATE ON public.load_runs "
                "FOR EACH ROW EXECUTE FUNCTION public.copy_load_run_write()"
            )
        )
    writes: list[tuple[object, ...]] = []
    try:
        yield writes
        writes.extend(
            rows(
                engine,
                text(
                    "SELECT status, stage, progress_done, progress_total "
                    "FROM public.load_run_writes ORDER BY id"
                ),
            )
        )
    finally:
        with engine.begin() as connection:
            connection.execute(text("DROP TRIGGER copy_load_run_write ON public.load_runs"))
            connection.execute(text("DROP FUNCTION public.copy_load_run_write()"))
            connection.execute(text("DROP TABLE public.load_run_writes"))


def test_load_records_each_stage(clean_engine: Engine, provider: Provider) -> None:
    """A running load records each stage in turn, with how far along it is.

    Downloading and unzipping count bytes, copying counts percent, and swapping has no
    count. The progress is cleared when the load ends.
    """
    write_zip(provider.folder, "tl_2026_us_state", STATES)
    archive = provider.folder / "tl_2026_us_state.zip"
    size = archive.stat().st_size
    unzipped = unzipped_size(archive)
    add_source(
        clean_engine,
        layer="boundaries.states",
        download_url=f"{provider.url}/tl_2026_us_state.zip",
        keep={"STUSPS": ["{state}"]},
    )

    with load_run_writes(clean_engine) as writes:
        load_states(clean_engine, "boundaries.states", ["TX"])

    running = [write for write in writes if write[0] == "running" and write[1] is not None]
    assert stage_order([write[1] for write in running]) == [
        "downloading",
        "unzipping",
        "copying",
        "swapping",
    ]
    last = {write[1]: write for write in running}
    assert last["downloading"] == ("running", "downloading", size, size)
    assert last["unzipping"] == ("running", "unzipping", unzipped, unzipped)
    assert last["copying"] == ("running", "copying", 100, 100)
    assert last["swapping"] == ("running", "swapping", None, None)
    assert current_run(clean_engine) == [("succeeded", None, None, None)]


def test_unzip_refuses_a_path_outside_its_folder(
    clean_engine: Engine,
    provider: Provider,
) -> None:
    """A zip holding a path that climbs out of the unzip folder fails the load."""
    folder, base_url = provider.folder, provider.url
    with zipfile.ZipFile(folder / "climbing.zip", "w") as archive:
        archive.writestr("../outside.shp", "x")
    add_source(clean_engine, layer="boundaries.states", download_url=f"{base_url}/climbing.zip")

    with pytest.raises(LoadError, match=r"outside\.shp"):
        load_states(clean_engine, "boundaries.states", ["TX"])


def test_restart_fails_interrupted_loads(clean_engine: Engine) -> None:
    """Loads left running when the API stopped are recorded as failed."""
    with clean_engine.begin() as connection:
        connection.execute(
            insert(LoadRun).values(
                layer="hydro.wetlands",
                state="TX",
                status="running",
                stage="downloading",
            ),
        )

    load.fail_interrupted_runs(clean_engine)

    assert rows(
        clean_engine,
        select(LoadRun.status, LoadRun.stage, LoadRun.error, LoadRun.finished_at.is_not(None)),
    ) == [("failed", None, "The API restarted during this load.", True)]


def test_check_link_reports_its_progress(provider: Provider) -> None:
    """Checking a link reports downloading, then unzipping, then reading the fields."""
    folder, base_url = provider.folder, provider.url
    write_zip(folder, "tl_2026_us_state", STATES)
    archive = folder / "tl_2026_us_state.zip"
    size = archive.stat().st_size
    unzipped = unzipped_size(archive)
    progress: list[tuple[str, int | None, int | None]] = []

    def report(stage: str, done: int | None, total: int | None) -> None:
        progress.append((stage, done, total))

    check_link(
        "boundaries.states",
        "TX",
        f"{base_url}/tl_2026_us_state.zip",
        "file",
        "ESRI Shapefile",
        progress=report,
    )

    assert stage_order([stage for stage, _, _ in progress]) == [
        "downloading",
        "unzipping",
        "reading",
    ]
    last = {stage: (done, total) for stage, done, total in progress}
    assert last == {
        "downloading": (size, size),
        "unzipping": (unzipped, unzipped),
        "reading": (None, None),
    }


def source_checks(engine: Engine) -> list[tuple[object, ...]]:
    """The layer, state, result, and error of every ``public.source_checks`` row."""
    return rows(
        engine,
        select(
            SourceCheck.layer, SourceCheck.state, SourceCheck.update_available, SourceCheck.error
        ).order_by(SourceCheck.checked_at, SourceCheck.id),
    )


def test_source_check_finds_a_newer_file(clean_engine: Engine, provider: Provider) -> None:
    """A source whose file changed since the last load is marked as having an update."""
    folder, base_url = provider.folder, provider.url
    add_state_outlines(clean_engine, base_url, folder, ["TX"])

    load.check_sources(clean_engine)
    later = time.time() + 3600
    os.utime(folder / "tl_2026_us_state.zip", (later, later))
    load.check_sources(clean_engine)

    assert source_checks(clean_engine) == [
        ("boundaries.states", "TX", False, None),
        ("boundaries.states", "TX", True, None),
    ]


def test_source_check_reports_each_source(clean_engine: Engine, provider: Provider) -> None:
    """A change check reports each layer and state before asking its sources.

    The two states share one national file, so the file is asked once, but each state is
    still reported and recorded.
    """
    folder, base_url = provider.folder, provider.url
    add_state_outlines(clean_engine, base_url, folder, ["LA", "TX"])
    progress: list[tuple[int, int, str, str]] = []

    def report(checked: int, total: int, layer: str, state: str) -> None:
        progress.append((checked, total, layer, state))

    count = load.check_sources(clean_engine, progress=report)

    assert count == 2
    assert progress == [
        (0, 2, "boundaries.states", "LA"),
        (1, 2, "boundaries.states", "TX"),
    ]
    assert len(source_checks(clean_engine)) == 2


def test_source_check_records_an_unreachable_source(
    clean_engine: Engine,
    provider: Provider,
) -> None:
    """A source that can't be reached is recorded with the reason."""
    folder, base_url = provider.folder, provider.url
    add_state_outlines(clean_engine, base_url, folder, ["TX"])
    (folder / "tl_2026_us_state.zip").unlink()

    load.check_sources(clean_engine)

    [(layer, state, update_available, error)] = source_checks(clean_engine)
    assert (layer, state, update_available) == ("boundaries.states", "TX", False)
    assert isinstance(error, str)
    assert "404" in error


# What ogr2ogr printed when a service dropped the connection, from a real failed load.
DROPPED_CONNECTION = (
    "ERROR 1: HTTP/2 stream 1 reset by server (error 0x2 INTERNAL_ERROR). You may set the "
    "CPL_CURL_IGNORE_ERROR configuration option to YES to try to ignore it.\n"
    "ERROR 1: Unable to open datasource `ESRIJSON:https://services.arcgis.com/QVENGdaPbd4LUkLV/"
    "arcgis/rest/services/USFWS_Critical_Habitat/FeatureServer/0/query?where=1%3D1&f=json' "
    "with the following drivers.\n  -> `MEM'\n  -> `FITS'\n  -> `PCIDSK'\n"
    "ERROR 1: libpodofo.so.2: cannot open shared object file: No such file or directory\n"
    "  -> `ESRI Shapefile'\n  -> `HTTP'\n"
)


def test_dropped_connection_is_explained() -> None:
    """A dropped connection says so in plain words, without GDAL's driver list."""
    assert explain_gdal_error(DROPPED_CONNECTION) == (
        "The provider's server dropped the connection partway through. "
        "This is usually temporary; try the load again later."
    )


# What ogr2ogr printed when a provider's server never answered, from a real failed load.
NO_ANSWER = (
    "ERROR 1: Failed to connect to gisweb.tceq.texas.gov:443 after 133016 ms: Could not "
    "connect to server\n"
    "ERROR 1: Unable to open datasource `ESRIJSON:https://gisweb.tceq.texas.gov/arcgis/rest/"
    "services/Public/Surface_Water/MapServer/5/query?where=1%3D1&f=json' "
    "with the following drivers.\n  -> `MEM'\n"
)


def test_server_that_never_answers_is_explained() -> None:
    """A server that can't be reached says so, instead of blaming the data."""
    assert explain_gdal_error(NO_ANSWER) == (
        "The provider's server didn't answer. The site may be down; try the load again later."
    )


# What ogr2ogr printed when a provider's server never finished connecting, from a real
# failed load during TCEQ's outage.
CONNECT_TIMEOUT = (
    "ERROR 1: Connection timed out after 60001 milliseconds\n"
    "ERROR 1: Unable to open datasource `ESRIJSON:https://gisweb.tceq.texas.gov/arcgis/rest/"
    "services/Public/Surface_Water/MapServer/2/query?where=1%3D1&f=json' "
    "with the following drivers.\n  -> `MEM'\n"
)


def test_connect_timeout_is_explained_as_no_answer() -> None:
    """A server that never finished connecting didn't answer; nothing was dropped."""
    assert explain_gdal_error(CONNECT_TIMEOUT) == (
        "The provider's server didn't answer. The site may be down; try the load again later."
    )


def test_unreadable_file_is_explained() -> None:
    """A file GDAL can't open says the link didn't give data it can read."""
    stderr = "ERROR 4: /tmp/work/dataset.shp not recognized as being in a supported file format.\n"

    assert explain_gdal_error(stderr) == (
        "The link didn't give data that can be read. Open it with Check link to see what "
        "it returns."
    )


def test_database_errors_leave_out_the_sql() -> None:
    """A database error shows the database's own message, without the SQL it ran."""
    error = DataError(
        "the statement that failed",
        {"param_1": "TX"},
        Exception("Geometry has M dimension but column does not\nDETAIL: more"),
    )

    assert readable_error(error) == "Geometry has M dimension but column does not"


def test_other_load_errors_are_shown_as_they_are() -> None:
    """Any other error shows its own message."""
    assert readable_error(LoadError("No enabled source for hydro.wetlands in TX")) == (
        "No enabled source for hydro.wetlands in TX"
    )


def test_other_errors_keep_only_the_error_lines() -> None:
    """Any other error keeps GDAL's error lines, without the driver list or library noise."""
    stderr = (
        "Warning 1: something minor\n"
        "ERROR 1: libpodofo.so.2: cannot open shared object file: No such file or directory\n"
        "ERROR 1: Field 'usps' not found.\n"
        "  -> `MEM'\n"
    )

    assert explain_gdal_error(stderr) == "Field 'usps' not found."


def test_swap_deadline_bounds_live_table_ddl(clean_engine: Engine, provider: Provider) -> None:
    add_state_outlines(clean_engine, provider.url, provider.folder, ["TX"])
    layer = "boundaries.states"
    source = plan_loads(clean_engine, layer, "TX")[0]
    with clean_engine.begin() as connection:
        connection.execute(text("CREATE TABLE staging.review_ddl (new_field text)"))

    with clean_engine.begin() as holder:
        holder.execute(text("LOCK TABLE boundaries.states IN ACCESS SHARE MODE"))
        with clean_engine.connect() as waiter:
            waiter.execute(text("SET LOCAL statement_timeout = '3s'"))
            token = load.LOAD_DEADLINE.set(time.monotonic() + 0.5)
            try:
                with pytest.raises(load.LoadDeadlineError):
                    load.swap(waiter, layer, "TX", [(source, "review_ddl")])
            finally:
                load.LOAD_DEADLINE.reset(token)

    assert "new_field" not in {
        column["name"]
        for column in inspect(clean_engine).get_columns("states", schema="boundaries")
    }
    assert rows(clean_engine, select(loaded_table(layer, "state").c.state)) == [("TX",)]


def test_stage_marker_disconnect_does_not_fail_the_load(
    clean_engine: Engine, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    write_zip(provider.folder, "states", STATES)
    add_source(clean_engine, layer="boundaries.states", download_url=f"{provider.url}/states.zip")
    record = load.record_progress
    stages: list[str] = []

    def record_with_disconnect(
        engine: Engine, run_ids: Sequence[int], stage: str, done: int | None, total: int | None
    ) -> None:
        if done is None and total is None:
            stages.append(stage)
            raise OperationalError(None, None, Exception("SSL EOF"), connection_invalidated=True)
        record(engine, run_ids, stage, done, total)

    monkeypatch.setattr(load, "record_progress", record_with_disconnect)
    load_states(clean_engine, "boundaries.states", ["TX"])

    assert stages == ["downloading", "copying", "swapping"]
    assert rows(clean_engine, select(LoadRun.status)) == [("succeeded",)]


def test_progress_disconnect_past_deadline_stops_buffered_updates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 0.0
    writes: list[int | None] = []

    def disconnect(
        _engine: Engine, _ids: Sequence[int], _stage: str, done: int | None, _total: int | None
    ) -> None:
        nonlocal now
        writes.append(done)
        now = 5
        raise OperationalError(None, None, Exception("SSL EOF"), connection_invalidated=True)

    monkeypatch.setattr(load, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(load, "record_progress", disconnect)
    token = load.LOAD_DEADLINE.set(5)
    run = load.LayerRun(create_engine("postgresql+psycopg://unused/db"), 74)
    try:
        with pytest.raises(load.LoadDeadlineError):
            load.read_progress(
                BytesIO(b"0...10...20..."),
                lambda done, total: run.record("copying", done, total),
                5,
            )
        with pytest.raises(load.LoadDeadlineError):
            run.record("copying", 50, 100)
    finally:
        load.LOAD_DEADLINE.reset(token)
    assert writes == [0]


def test_progress_drain_checks_deadline_before_reporting_final_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 0.0
    reported: list[int] = []

    def report(done: int, _total: int | None) -> None:
        nonlocal now
        reported.append(done)
        now = 5

    monkeypatch.setattr(load, "time", SimpleNamespace(monotonic=lambda: now))
    with pytest.raises(load.LoadDeadlineError):
        load.read_progress(BytesIO(b"0...10"), report, 5)
    assert reported == [0]


@pytest.mark.parametrize("blocker", ["row_lock", "view_lock", "slow_delete"])
def test_swap_deadline_rolls_back_replacement(
    clean_engine: Engine, provider: Provider, blocker: str
) -> None:
    add_state_outlines(clean_engine, provider.url, provider.folder, ["TX"])
    layer = "boundaries.states"
    [source] = plan_loads(clean_engine, layer, "TX")
    with clean_engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE staging.deadline_outline AS "
                "SELECT stusps, geom FROM boundaries.states"
            )
        )
    if blocker == "slow_delete":
        with clean_engine.begin() as connection:
            connection.execute(
                text(
                    "CREATE FUNCTION staging.slow_delete() RETURNS trigger LANGUAGE plpgsql "
                    "AS $$ BEGIN PERFORM pg_sleep(2); RETURN OLD; END $$"
                )
            )
            connection.execute(
                text(
                    "CREATE TRIGGER slow_delete BEFORE DELETE ON boundaries.states FOR EACH ROW "
                    "EXECUTE FUNCTION staging.slow_delete()"
                )
            )
    try:
        with clean_engine.begin() as holder:
            if blocker == "view_lock":
                holder.execute(text("LOCK TABLE boundaries.states_tx IN ACCESS SHARE MODE"))
            elif blocker == "row_lock":
                holder.execute(text("SELECT * FROM boundaries.states FOR UPDATE"))
            with clean_engine.connect() as waiter:
                waiter.execute(text("SET LOCAL statement_timeout = '3s'"))
                token = load.LOAD_DEADLINE.set(time.monotonic() + 0.5)
                try:
                    with pytest.raises(load.LoadDeadlineError) as raised:
                        load.swap(waiter, layer, "TX", [(source, "deadline_outline")])
                finally:
                    load.LOAD_DEADLINE.reset(token)
        if blocker == "slow_delete":
            cause = raised.value.__cause__
            assert isinstance(cause, OperationalError)
            assert getattr(cause.orig, "sqlstate", None) == "57014"
    finally:
        with clean_engine.begin() as connection:
            connection.execute(text("DROP TABLE staging.deadline_outline"))
            if blocker == "slow_delete":
                connection.execute(text("DROP TRIGGER slow_delete ON boundaries.states"))
                connection.execute(text("DROP FUNCTION staging.slow_delete()"))

    assert rows(clean_engine, select(loaded_table(layer, "state").c.state)) == [("TX",)]
    assert rows(clean_engine, select(loaded_table("boundaries.states_tx", "state").c.state)) == [
        ("TX",)
    ]


@pytest.mark.parametrize("server_timeout", [False, True])
def test_success_update_deadline_rolls_back_rows_view_and_history(
    clean_engine: Engine,
    provider: Provider,
    monkeypatch: pytest.MonkeyPatch,
    *,
    server_timeout: bool,
) -> None:
    add_state_outlines(clean_engine, provider.url, provider.folder, ["TX"])
    layer = "boundaries.states"
    states = loaded_table(layer, "name")
    view = loaded_table("boundaries.states_tx", "name")
    with clean_engine.begin() as connection:
        connection.execute(update(states).values(name="Previously loaded Texas"))

    finalize = load.finalize_run
    set_timeout = load.set_database_deadline
    clock = time.monotonic
    offset = 0.0
    swapped = False
    swap = load.swap

    def record_swap(connection, name: str, state: str, staged) -> int:
        nonlocal swapped
        count = swap(connection, name, state, staged)
        swapped = True
        return count

    def remaining(connection, ends: float) -> None:
        if swapped and server_timeout:
            ends = clock() + 0.05
        set_timeout(connection, ends)

    def stop_during_finalize(connection, run_id: int, **values: Any) -> None:
        nonlocal offset
        if values["status"] == "succeeded":
            if server_timeout:
                connection.execute(text("SELECT pg_sleep(1)"))
            finalize(connection, run_id, **values)
            offset = load.settings.reference_load_timeout
        else:
            finalize(connection, run_id, **values)

    monkeypatch.setattr(load, "time", SimpleNamespace(monotonic=lambda: clock() + offset))
    monkeypatch.setattr(load, "set_database_deadline", remaining)
    monkeypatch.setattr(load, "swap", record_swap)
    monkeypatch.setattr(load, "finalize_run", stop_during_finalize)
    with pytest.raises(LoadsFailedError, match="took longer"):
        load_states(clean_engine, layer, ["TX"])

    assert rows(clean_engine, select(states.c.name)) == [("Previously loaded Texas",)]
    assert rows(clean_engine, select(view.c.name)) == [("Previously loaded Texas",)]
    assert rows(clean_engine, select(LoadRun.status).order_by(LoadRun.id)) == [
        ("succeeded",),
        ("failed",),
    ]


@pytest.mark.parametrize("confirm_status", [False, True])
def test_lost_commit_response_uses_persisted_load_outcome(
    clean_engine: Engine,
    provider: Provider,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    *,
    confirm_status: bool,
) -> None:
    add_state_outlines(clean_engine, provider.url, provider.folder, ["TX"])
    layer = "boundaries.states"
    begin = clean_engine.begin
    connect = clean_engine.connect
    finalize = load.finalize_run
    success_connection: Connection | None = None
    unavailable = 0

    def mark_success(connection: Connection, run_id: int, **values: Any) -> None:
        nonlocal success_connection
        finalize(connection, run_id, **values)
        if values["status"] == "succeeded":
            success_connection = connection

    @contextmanager
    def lose_commit_response() -> Iterator[Connection]:
        nonlocal unavailable
        with begin() as connection:
            yield connection
        if connection is success_connection:
            unavailable = 0 if confirm_status else 2
            raise OperationalError(
                None, None, Exception("lost commit reply"), connection_invalidated=True
            )

    def connect_after_commit() -> Connection:
        nonlocal unavailable
        if unavailable:
            unavailable -= 1
            raise OperationalError(
                None, None, Exception("no connection"), connection_invalidated=True
            )
        return connect()

    monkeypatch.setattr(load, "finalize_run", mark_success)
    monkeypatch.setattr(clean_engine, "begin", lose_commit_response)
    monkeypatch.setattr(clean_engine, "connect", connect_after_commit)

    def succeeded_count() -> float:
        return (
            REGISTRY.get_sample_value(
                "atlas_loads_finished_total", {"status": "succeeded", "layer": layer}
            )
            or 0.0
        )

    before = succeeded_count()
    if confirm_status:
        load_states(clean_engine, layer, ["TX"])
        assert "load_success_confirmed" in events(caplog)
    else:
        with pytest.raises(load.LoadOutcomeUnknownError, match="could not be verified"):
            load_states(clean_engine, layer, ["TX"])
        unknown = find(caplog, "load_outcome_unknown")
        assert unknown["original_error"]["error_category"] == "database_connectivity_failure"
        assert unknown["original_error"]["error_location"] != unknown["error_location"]

    assert succeeded_count() - before == int(confirm_status)
    assert "load_failed" not in events(caplog)
    assert rows(clean_engine, select(LoadRun.status)) == [("succeeded",), ("succeeded",)]


def test_each_new_column_gets_only_the_remaining_deadline(
    clean_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = time.monotonic
    offset = 0.0
    budgets: list[int] = []

    def observe(connection, _cursor, statement, _params, _context, _many) -> None:
        nonlocal offset
        if statement.startswith("ALTER TABLE"):
            timeout = connection.scalar(text("SELECT current_setting('lock_timeout')"))
            budgets.append(int(timeout.removesuffix("ms")))
            offset += 0.3

    monkeypatch.setattr(load, "time", SimpleNamespace(monotonic=lambda: clock() + offset))
    staged = load.Table(
        "incoming",
        load.MetaData(),
        load.Column("first", load.Text),
        load.Column("second", load.Text),
    )
    with clean_engine.begin() as connection:
        table = load.layer_table(connection, "boundaries.states")
        event.listen(connection, "before_cursor_execute", observe)
        try:
            load.add_columns(connection, table, [staged], clock() + 0.9)
        finally:
            event.remove(connection, "before_cursor_execute", observe)

    assert len(budgets) == 2
    assert 0 < budgets[1] <= budgets[0] - 250
