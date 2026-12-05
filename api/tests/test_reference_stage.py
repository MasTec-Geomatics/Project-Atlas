"""Tests for the connection string the loader gives ``ogr2ogr``.

``stage`` is called with an engine that never connects, and ``run_gdal`` is replaced so
the test reads the command it would run instead of running it.
"""

import pytest
from psycopg.conninfo import conninfo_to_dict
from sqlalchemy import URL, create_engine

from src.reference import load
from src.reference.load import Load

CERTIFICATE = "/etc/Atlas Certificates/reference ca.crt"
ATLAS_LOGIN = "not-in-the-connection-string"


def staged_connection(monkeypatch: pytest.MonkeyPatch, url: URL) -> dict[str, str | int | None]:
    """Stage a source with an engine for ``url`` and return its parsed connection string.

    Args:
        monkeypatch: Replaces ``run_gdal`` for the test.
        url: The database URL the engine is created from.

    Returns:
        The connection options ``ogr2ogr`` would get, as libpq reads them.
    """
    commands: list[list[str]] = []

    def recording_run_gdal(_tool: str, gdal_arguments: list[str], **_options: object) -> str:
        commands.append(gdal_arguments)
        return ""

    monkeypatch.setitem(vars(load), "run_gdal", recording_run_gdal)
    source = Load(
        layer="hydro.wetlands",
        state="TX",
        url="https://example.com/wetlands.zip",
        access_type="file",
        format="GPKG",
        source_layer=None,
        keep={},
        clip_to_state=False,
    )

    load.stage(create_engine(url), source, "wetlands.gpkg", "hydro_wetlands_tx_0")

    [arguments] = commands
    connection = arguments[arguments.index("PostgreSQL") + 1]
    assert connection.startswith("PG:")
    return conninfo_to_dict(connection.removeprefix("PG:"))


def test_certificate_path_with_spaces_reaches_ogr2ogr(monkeypatch: pytest.MonkeyPatch) -> None:
    """A root certificate path with spaces reaches ``ogr2ogr`` whole."""
    url = URL.create(
        "postgresql+psycopg",
        username="atlas",
        password=ATLAS_LOGIN,
        host="db.example.com",
        port=25060,
        database="reference",
        query={"sslmode": "verify-full", "sslrootcert": CERTIFICATE},
    )

    assert staged_connection(monkeypatch, url) == {
        "host": "db.example.com",
        "port": "25060",
        "dbname": "reference",
        "user": "atlas",
        "sslmode": "verify-full",
        "sslrootcert": CERTIFICATE,
    }


def test_password_stays_out_of_the_connection_string(monkeypatch: pytest.MonkeyPatch) -> None:
    """The password goes to ``ogr2ogr`` in ``PGPASSWORD``, never in its connection string."""
    url = URL.create(
        "postgresql+psycopg",
        username="atlas",
        password=ATLAS_LOGIN,
        host="localhost",
        database="reference",
    )

    connection = staged_connection(monkeypatch, url)

    assert "password" not in connection
    assert connection["port"] == "5432"
