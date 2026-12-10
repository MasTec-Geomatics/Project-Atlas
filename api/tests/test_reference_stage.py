"""Tests for staging: the loader's ``ogr2ogr`` copy of a dataset into the database.

The copy really runs. The connection string tests read the command line of the running
``ogr2ogr`` from ``/proc``, the way anyone on the server could see it, while it reads a
file from the slow provider server (tests/nginx.conf).
"""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import URL, Engine, create_engine, func, inspect, select

from src.reference import load
from src.reference.load import LOAD_DEADLINE, Load, LoadError
from tests.conftest import Provider
from tests.datasets import WETLANDS, write_zip
from tests.test_reference_load import loaded_table, rows

CERTIFICATE = "/etc/Atlas Certificates/reference ca.crt"
ATLAS_LOGIN = "not-in-the-connection-string"

# How long ogr2ogr is given to show up in /proc before the test gives up.
APPEAR_TIMEOUT = 10.0

# The deadline that stops the stalled ogr2ogr once its command line has been read.
STAGE_DEADLINE = 3.0


def wetlands_load(url: str) -> Load:
    """A wetlands load for Texas from ``url``."""
    return Load(
        layer="hydro.wetlands",
        state="TX",
        url=url,
        access_type="file",
        format="ESRI Shapefile",
        source_layer=None,
        keep={},
        clip_to_state=False,
    )


def test_stage_copies_the_dataset_into_its_staging_table(
    clean_engine: Engine, provider: Provider
) -> None:
    """Every feature is copied into ``staging.<name>``, logging in with the engine's login."""
    write_zip(provider.folder, "wetlands", WETLANDS)
    dataset = f"/vsizip/{provider.folder / 'wetlands.zip'}"

    load.stage(
        clean_engine,
        wetlands_load(f"{provider.url}/wetlands.zip"),
        dataset,
        "hydro_wetlands_tx_staged",
    )

    staged = loaded_table("staging.hydro_wetlands_tx_staged", "attribute")
    try:
        assert rows(clean_engine, select(func.count()).select_from(staged)) == [(2,)]
    finally:
        with clean_engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE staging.hydro_wetlands_tx_staged")


def test_stage_leaves_no_gdal_metadata_schema(clean_engine: Engine, provider: Provider) -> None:
    """Staging adds no ``ogr_system_tables`` schema to the database.

    GDAL keeps layer metadata in that schema, created with ``CREATE SCHEMA IF NOT EXISTS``
    when it logs in as a superuser, as the test database's login does. Two loads staging at
    the same moment can both run that statement, and one of them fails.
    """
    write_zip(provider.folder, "wetlands", WETLANDS)
    dataset = f"/vsizip/{provider.folder / 'wetlands.zip'}"

    load.stage(
        clean_engine,
        wetlands_load(f"{provider.url}/wetlands.zip"),
        dataset,
        "hydro_wetlands_tx_metadata",
    )

    try:
        assert "ogr_system_tables" not in inspect(clean_engine).get_schema_names()
    finally:
        with clean_engine.begin() as connection:
            connection.exec_driver_sql("DROP TABLE staging.hydro_wetlands_tx_metadata")


def ogr2ogr_arguments(staged_name: str) -> list[str]:
    """Wait for the running ``ogr2ogr`` that stages ``staged_name`` and return its arguments.

    Args:
        staged_name: The staging table name, which is on that command line only.

    Returns:
        The command line, as ``/proc/<pid>/cmdline`` shows it to anyone on the machine.
    """
    gives_up = time.monotonic() + APPEAR_TIMEOUT
    while time.monotonic() < gives_up:
        for cmdline in Path("/proc").glob("[0-9]*/cmdline"):
            try:
                arguments = cmdline.read_bytes().decode().split("\0")
            except OSError:
                continue
            if arguments[0].endswith("ogr2ogr") and any(staged_name in a for a in arguments):
                return arguments
        time.sleep(0.05)
    pytest.fail(f"ogr2ogr for {staged_name} never started")


@contextmanager
def staging_from_slow_server(url: URL, provider: Provider) -> Iterator[list[str]]:
    """Start staging a file from the slow server, and yield ``ogr2ogr``'s command line.

    ``ogr2ogr`` reads the file before it connects to the database, so it's still running,
    and hasn't used the connection yet, when its command line is read. The load's deadline
    then stops it.

    Args:
        url: The database URL the engine is created from.
        provider: The test's folder on the provider server.

    Yields:
        ``ogr2ogr``'s arguments.
    """
    (provider.folder / "large.zip").write_bytes(b"x" * 10_000)
    staged_name = f"hydro_wetlands_tx_{provider.name.lower()}"
    errors: list[LoadError] = []

    def stage() -> None:
        token = LOAD_DEADLINE.set(time.monotonic() + STAGE_DEADLINE)
        try:
            load.stage(
                create_engine(url),
                wetlands_load(f"{provider.slow_url}/large.zip"),
                f"/vsicurl/{provider.slow_url}/large.zip",
                staged_name,
            )
        except LoadError as error:
            errors.append(error)
        finally:
            LOAD_DEADLINE.reset(token)

    staging = threading.Thread(target=stage)
    staging.start()
    try:
        yield ogr2ogr_arguments(staged_name)
    finally:
        staging.join()
    assert errors, "ogr2ogr should have been stopped at the load's deadline"


def connection_options(arguments: list[str]) -> dict[str, str | int | None]:
    """Parse the ``PG:`` connection string in ``ogr2ogr``'s arguments, as libpq reads it."""
    connection = arguments[arguments.index("PostgreSQL") + 1]
    assert connection.startswith("PG:")
    return conninfo_to_dict(connection.removeprefix("PG:"))


def test_certificate_path_with_spaces_reaches_ogr2ogr(provider: Provider) -> None:
    """A root certificate path with spaces reaches ``ogr2ogr`` whole."""
    url = URL.create(
        "postgresql+psycopg",
        username="atlas",
        password=ATLAS_LOGIN,
        host="db.example.com",
        port=25060,
        database="reference",
        query={"sslmode": "verify-full", "sslrootcert": CERTIFICATE, "connect_timeout": "15"},
    )

    with staging_from_slow_server(url, provider) as arguments:
        assert connection_options(arguments) == {
            "host": "db.example.com",
            "port": "25060",
            "dbname": "reference",
            "user": "atlas",
            "sslmode": "verify-full",
            "sslrootcert": CERTIFICATE,
            "connect_timeout": "15",
        }


def test_password_stays_out_of_the_command_line(provider: Provider) -> None:
    """The password goes to ``ogr2ogr`` in ``PGPASSWORD``, never on its command line."""
    url = URL.create(
        "postgresql+psycopg",
        username="atlas",
        password=ATLAS_LOGIN,
        host="localhost",
        database="reference",
    )

    with staging_from_slow_server(url, provider) as arguments:
        assert not any(ATLAS_LOGIN in argument for argument in arguments)
        assert connection_options(arguments)["port"] == "5432"
