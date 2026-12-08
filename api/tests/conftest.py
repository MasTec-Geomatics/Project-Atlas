"""Shared pytest fixtures.

Every service the tests use runs for real in a container that testcontainers starts: a
PostGIS database, a web server (nginx) standing in for a data provider's download server,
and a share server standing in for a GoAnywhere share page. Nothing in the app is replaced
with a fake.
"""

import re
import shutil
import tempfile
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import pytest
from sqlalchemy import Engine, MetaData, Table, create_engine, delete, inspect
from sqlalchemy.schema import DropView
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import HttpWaitStrategy, LogMessageWaitStrategy

from src.app import app
from src.reference import load
from src.reference.api import get_reference_engine
from src.reference.models.public import LoadRun, Source, SourceCheck
from tests.migrations import migrate_reference

# The same PostGIS image CI uses.
POSTGIS_IMAGE = "docker.io/postgis/postgis:18-3.6"

# The web server that serves the test datasets, the way a provider serves its downloads.
NGINX_IMAGE = "docker.io/library/nginx:alpine"

# Runs the share server (tests/share_server.py), which answers like a GoAnywhere share.
PYTHON_IMAGE = "docker.io/library/python:3.14-alpine"
SHARE_SERVER_SCRIPT = Path(__file__).resolve().parent / "share_server.py"

# A download in the share server's output, such as "download /abc/well001.zip".
SHARE_DOWNLOAD = re.compile(r"^download /([^/]+)/(\S+)$", re.MULTILINE)

# How nginx serves the test datasets, including a server that's down and a slow one.
NGINX_CONF = Path(__file__).resolve().parent / "nginx.conf"

# The path of each request in nginx's request log, such as "GET /abc/states.zip HTTP/1.1".
REQUEST_PATH = re.compile(r'"(?:GET|HEAD) (\S+) HTTP')

# Creates the reference_reader and reference_maintainer roles the migrations grant to.
REFERENCE_SETUP_SQL = (
    Path(__file__).resolve().parents[2] / "deploy" / "local" / "reference-setup.sql"
)

# Schemas that hold layer tables.
LAYER_SCHEMAS = ("boundaries", "hydro", "energy", "storage")


@pytest.fixture(scope="session")
def reference_engine() -> Iterator[Engine]:
    """Engine for a reference database in its own PostGIS container, migrated to head.

    Testcontainers starts the container when the test run starts and removes it when the
    run ends, so the tests never touch a database from the settings or ``.env``. The
    roles come from ``deploy/local/reference-setup.sql``, the same file the local setup
    runs.

    Yields:
        Engine connected to the migrated reference database in the container.
    """
    # The image runs every .sql file in /docker-entrypoint-initdb.d when the database is
    # first created, after PostGIS's own setup script.
    postgres = PostgresContainer(
        POSTGIS_IMAGE, dbname="reference", driver="psycopg"
    ).with_copy_into_container(
        REFERENCE_SETUP_SQL, "/docker-entrypoint-initdb.d/20-reference-setup.sql"
    )

    with postgres:
        engine = create_engine(postgres.get_connection_url())
        migrate_reference(engine, "head", upgrade=True)
        yield engine
        engine.dispose()


def empty_sources_and_runs(engine: Engine) -> None:
    """Delete every ``public.sources``, ``public.load_runs``, and ``public.source_checks`` row."""
    with engine.begin() as connection:
        connection.execute(delete(Source))
        connection.execute(delete(LoadRun))
        connection.execute(delete(SourceCheck))


@pytest.fixture
def clean_engine(reference_engine: Engine) -> Iterator[Engine]:
    """The reference test database with no sources, load runs, or source checks, before and after.

    Yields:
        Engine connected to the reference test database.
    """
    empty_sources_and_runs(reference_engine)
    yield reference_engine
    empty_sources_and_runs(reference_engine)


@pytest.fixture
def api_engine(clean_engine: Engine) -> Iterator[Engine]:
    """Point the API at the reference test database, with no sources, load runs, or source checks.

    Yields:
        Engine connected to the reference test database.
    """
    app.dependency_overrides[get_reference_engine] = lambda: clean_engine
    yield clean_engine
    app.dependency_overrides.clear()


@dataclass(frozen=True)
class ProviderServer:
    """The nginx container serving the test datasets.

    Attributes:
        container: The running nginx container.
        folder: The folder nginx serves.
        base_url: The server's address, such as ``http://localhost:32768``.
    """

    container: DockerContainer
    folder: Path
    base_url: str


@dataclass(frozen=True)
class Provider:
    """One test's own folder on the provider server.

    Attributes:
        server: The provider server.
        folder: The test's folder; a file written here can be downloaded at once.
        name: The folder's name, which is also its path on the server.
    """

    server: ProviderServer
    folder: Path
    name: str

    @property
    def url(self) -> str:
        """The folder's address, for a file served the normal way."""
        return f"{self.server.base_url}/{self.name}"

    @property
    def paced_url(self) -> str:
        """The folder's address on the paced server, which sends 1 KB a second."""
        return f"{self.server.base_url}/paced/{self.name}"

    @property
    def other_host_url(self) -> str:
        """The paced address by the server's other name, which the loader counts as a second host.

        ``localhost`` and ``127.0.0.1`` reach the same server, but host limits go by name.
        """
        parts = urlsplit(self.paced_url)
        other = "127.0.0.1" if parts.hostname == "localhost" else "localhost"
        return parts._replace(netloc=f"{other}:{parts.port}").geturl()

    @property
    def slow_url(self) -> str:
        """The folder's address on the slow server, which sends one byte a second."""
        return f"{self.server.base_url}/slow/{self.name}"

    @property
    def unavailable_url(self) -> str:
        """The folder's address on the server that's down, which answers every request 503."""
        return f"{self.server.base_url}/unavailable/{self.name}"

    def requests(self, file_name: str) -> list[str]:
        """Return every request the server got for a file in this folder, from nginx's log.

        Args:
            file_name: The file, such as ``tl_2026_us_state.zip``.

        Returns:
            The path of each request, in order.
        """
        stdout, _ = self.server.container.get_logs()
        paths = REQUEST_PATH.findall(stdout.decode())
        return [path for path in paths if path.endswith(f"/{self.name}/{file_name}")]


@pytest.fixture(scope="session")
def provider_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ProviderServer]:
    """The nginx container, serving a folder the way a provider's server serves downloads.

    The folder is mounted into the container, so a file a test writes there can be
    downloaded at once.

    Yields:
        The running server.
    """
    folder = tmp_path_factory.mktemp("provider")
    # nginx runs as its own user in the container, so the folder must be readable by all.
    folder.chmod(0o755)
    nginx = (
        DockerContainer(NGINX_IMAGE)
        .with_volume_mapping(folder, "/usr/share/nginx/html", "ro")
        .with_copy_into_container(NGINX_CONF, "/etc/nginx/conf.d/default.conf")
        .with_exposed_ports(80)
        # The port opens on this machine before nginx answers in the container, so wait for
        # a real answer.
        .waiting_for(HttpWaitStrategy(80, "/no-content/").for_status_code(204))
    )

    with nginx:
        # The container serves plain HTTP on port 80, like the providers' download links.
        address = f"{nginx.get_container_host_ip()}:{nginx.get_exposed_port(80)}"
        yield ProviderServer(nginx, folder, urlunsplit(("http", address, "", "", "")))


def drop_layer_tables(engine: Engine) -> None:
    """Drop every layer table and view a load created, so each test starts with none."""
    inspector = inspect(engine)
    with engine.begin() as connection:
        for schema in LAYER_SCHEMAS:
            for view in inspector.get_view_names(schema=schema):
                connection.execute(DropView(Table(view, MetaData(), schema=schema)))
            for table in inspector.get_table_names(schema=schema):
                if (schema, table) != ("storage", "raster_assets"):
                    Table(table, MetaData(), schema=schema).drop(connection)


@pytest.fixture
def provider(provider_server: ProviderServer, clean_engine: Engine) -> Iterator[Provider]:
    """A folder of its own on the provider server, with no layer tables or downloads.

    Each test gets its own folder, so files from one test are never downloaded by another.

    Yields:
        The test's folder on the server.
    """
    # mkdtemp makes the folder readable only by its owner; nginx has to read it too.
    folder = Path(tempfile.mkdtemp(dir=provider_server.folder))
    folder.chmod(0o755)
    drop_layer_tables(clean_engine)
    try:
        yield Provider(provider_server, folder, folder.name)
    finally:
        shutil.rmtree(load.DOWNLOADS_DIR, ignore_errors=True)
        drop_layer_tables(clean_engine)


@dataclass(frozen=True)
class ShareServer:
    """The container running the share server.

    Attributes:
        container: The running Python container.
        folder: The folder whose subfolders are the shares.
        base_url: The server's address, such as ``http://localhost:32769``.
    """

    container: DockerContainer
    folder: Path
    base_url: str


@dataclass(frozen=True)
class Share:
    """One test's own share on the share server.

    Attributes:
        server: The share server.
        folder: The share's folder; a file written here is listed in the share at once.
        name: The folder's name, which is also the share's path on the server.
    """

    server: ShareServer
    folder: Path
    name: str

    @property
    def url(self) -> str:
        """The share page's address."""
        return f"{self.server.base_url}/{self.name}/link/share"

    @property
    def other_page_url(self) -> str:
        """The address of a page on the same server that isn't a share page."""
        return f"{self.server.base_url}/{self.name}/link/other"

    def downloads(self) -> list[str]:
        """Return the name of each file downloaded from this share, in order."""
        stdout, _ = self.server.container.get_logs()
        return [
            name for share, name in SHARE_DOWNLOAD.findall(stdout.decode()) if share == self.name
        ]


@pytest.fixture(scope="session")
def share_server(tmp_path_factory: pytest.TempPathFactory) -> Iterator[ShareServer]:
    """A Python container running the share server, serving the shares in a folder.

    Yields:
        The running server.
    """
    folder = tmp_path_factory.mktemp("shares")
    # The server runs as root in the container, which rootless Podman maps to the folder's
    # owner, but the folder is opened up anyway so it never depends on that mapping.
    folder.chmod(0o755)
    server = (
        DockerContainer(PYTHON_IMAGE)
        .with_volume_mapping(folder, "/share", "ro")
        .with_copy_into_container(SHARE_SERVER_SCRIPT, "/share_server.py")
        .with_command("python /share_server.py")
        .with_exposed_ports(8000)
        # The port opens on this machine before the server listens in the container, and a
        # request sent in between is reset, so wait for the server's own "listening" line.
        .waiting_for(LogMessageWaitStrategy("Serving shares from"))
    )

    with server:
        address = f"{server.get_container_host_ip()}:{server.get_exposed_port(8000)}"
        yield ShareServer(server, folder, urlunsplit(("http", address, "", "", "")))


@pytest.fixture
def share(share_server: ShareServer, clean_engine: Engine) -> Iterator[Share]:
    """A share of its own on the share server, with no layer tables or downloads.

    Yields:
        The test's share.
    """
    folder = Path(tempfile.mkdtemp(dir=share_server.folder))
    folder.chmod(0o755)
    drop_layer_tables(clean_engine)
    try:
        yield Share(share_server, folder, folder.name)
    finally:
        shutil.rmtree(load.DOWNLOADS_DIR, ignore_errors=True)
        drop_layer_tables(clean_engine)
