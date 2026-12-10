"""The reference loader (ADR 0018).

There is one loader for every layer. Everything that differs between layers is data in
``public.sources``: the link, access type, format, layer name inside the file, rows to
keep, and whether to cut the data at the state line.

A load is one layer for one state. It uses every enabled source the layer has for that
state, or the layer's federal sources when it has none for the state. A federal-only load,
such as the admin page's **All states (Federal only)**, uses only the federal sources.
``{state}`` and ``{fips}`` in a source's link, layer name, and keep values are filled in for
the state.

A ``share`` source is a GoAnywhere share page, such as the RRC's county downloads. Its
``file_name`` picks the files to load, with ``{county}`` standing for any county code,
such as ``pipeline{county}.zip``. Each file is loaded with its county filled in its layer
name, such as ``pipe001l``. A file without that layer, such as a county with no
government land, is left out.

Each load goes through the same steps:

1. Download each file with ``httpx`` into the kept downloads folder, or use the file
   Check link already downloaded there, then unzip it. A web service is read directly.
2. Stage each source as-is into the ``staging`` schema with ``ogr2ogr``, reprojected to
   EPSG:4326, with every provider field in lowercase.
3. Swap the state's rows into the layer table in one transaction. The loader creates the
   table the first time, adds any new provider field as a column, and never drops one.
   It also creates the state's view, such as ``energy.pipelines_tx``, for QGIS. Users see
   the previous data until that transaction commits.
4. Record the run in ``public.load_runs``: ``queued`` from the moment it's asked for, then
   ``running`` with its stage (downloading, unzipping, copying, swapping) and how far
   along the stage is, for the admin page, then how it ended.
5. Delete the kept downloads once no running load needs them. After a failed load they
   stay, for the next load to use.

Several loads run at once, across every request: up to ``reference_max_loads`` in
total, and up to each provider server's limit. A server at its limit doesn't hold up
loads for other servers. Loads that
share a link download it once. ``boundaries.states`` loads run first, because loads cut
at the state line read the outlines.

A change check asks each loaded layer's sources whether their files changed since the
last load, without downloading them, and records the answer in ``public.source_checks``.
"""

import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import tempfile
import threading
import time
import zipfile
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from concurrent.futures import Future
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from pathlib import Path, PurePosixPath
from typing import IO, Any
from urllib.parse import urlparse

import httpx
import structlog
from alembic.migration import MigrationContext
from alembic.operations import Operations
from geoalchemy2 import Geometry
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr
from sqlalchemy import (
    BigInteger,
    Column,
    ColumnElement,
    Connection,
    Engine,
    Identity,
    Index,
    MetaData,
    Select,
    Table,
    Text,
    cast,
    delete,
    func,
    insert,
    inspect,
    literal,
    or_,
    select,
    text,
    update,
)
from sqlalchemy import column as sql_column
from sqlalchemy import table as sql_table
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateView, DropView

from src.core.config import settings
from src.reference.models.public import LoadRun, Source, SourceCheck
from src.reference.share import Share, ShareError, open_share, stream_file
from src.reference.state_codes import STATE_FIPS

log = structlog.get_logger(__name__)

STAGING_SCHEMA = "staging"

# Connect and read timeouts. Read is per chunk, so large downloads are not cut off. A
# server that keeps sending a little at a time is stopped by the load's deadline instead.
DOWNLOAD_TIMEOUT_SECONDS = 60.0
DOWNLOAD_TIMEOUT = httpx.Timeout(DOWNLOAD_TIMEOUT_SECONDS)

# When the running load has to finish, from ``time.monotonic()``. Set by ``run_layer`` for
# its thread. Downloads and GDAL tools outside a load get their own deadline.
LOAD_DEADLINE: ContextVar[float | None] = ContextVar("load_deadline", default=None)

# Set when the running load is canceled. Set by ``run_layer`` for its thread. Downloads and
# GDAL tools stop soon after it's set.
LOAD_CANCEL: ContextVar[threading.Event | None] = ContextVar("load_cancel", default=None)

# The cancel event of each load running in this API process, by run id.
RUNNING_LOADS: dict[int, threading.Event] = {}
RUNNING_LOADS_LOCK = threading.Lock()

# Seconds between a GDAL tool's checks for its load's cancel or deadline.
STOP_CHECK_INTERVAL = 0.5

# The PostgreSQL advisory lock held while a request checks and records its queued loads.
QUEUE_LOCK_KEY = 4_120_011

# Downloads kept between Check link and the load, so a file is downloaded once.
DOWNLOADS_DIR = settings.reference_work_dir / "downloads"

# Seconds between progress reports, so a large download or unzip isn't reported per chunk.
PROGRESS_INTERVAL = 1.0

# Bytes read at a time while unzipping, so a large file reports its progress as it goes.
UNZIP_CHUNK_SIZE = 1024 * 1024

# GDAL's OpenStreetMap settings, with power line tags as their own fields.
OSM_CONFIG = Path(__file__).with_name("osmconf.ini")

# Reports how far along one step is: how much is done, then the total if known. Bytes
# while downloading or unzipping, percent while copying.
Counted = Callable[[int, int | None], None]

# Reports a stage (``downloading``, ``unzipping``, or ``reading``) and how far along it
# is, the way ``Counted`` does. ``reading`` has no count.
Progress = Callable[[str, int | None, int | None], None]

# Reports a change check's next source: how many are checked so far, how many there are,
# and the layer and state about to be checked.
SourcesProgress = Callable[[int, int, str, str], None]

# GDAL format name to the dataset's file suffix inside a downloaded zip.
DATASET_SUFFIXES = {
    "ESRI Shapefile": ".shp",
    "GPKG": ".gpkg",
    "OpenFileGDB": ".gdb",
    "GeoJSON": ".geojson",
    "OSM": ".osm.pbf",
}

# Prefix GDAL needs to read a web service in a given format.
SERVICE_PREFIXES = {"ESRIJSON": "ESRIJSON:", "WFS": "WFS:"}

# Columns every layer table has. A provider field with one of these names is kept as
# ``source_<name>``, such as ``source_state``.
FRAMEWORK_COLUMNS = ("id", "state", "geom")

# Columns ogr2ogr adds to a staged table that aren't provider fields.
STAGING_COLUMNS = ("ogc_fid", "geom")

# State outlines, used to cut layers at the state line. Created by a load, not a model.
STATES = sql_table("states", sql_column("state"), sql_column("geom"), schema="boundaries")

# Stands for any county code in a share source's file and layer names, such as ``001``.
COUNTY = "{county}"

# A layer name is ``schema.table`` in lowercase, outside the schemas Atlas manages.
LAYER_NAME = re.compile(r"^(?!public\.|staging\.)[a-z][a-z0-9_]*\.[a-z][a-z0-9_]*$")

# The layer other loads read state outlines from, so its loads run first.
STATES_LAYER = f"{STATES.schema}.{STATES.name}"

# Provider servers with their own limit on loads at once, by host name.
HOST_LOAD_LIMITS = settings.reference_host_load_limits


class LoadError(Exception):
    """A load failed for a reason the maintainer has to look at."""


class LoadAlreadyActiveError(LoadError):
    """A layer and state asked for already has a queued or running load.

    Attributes:
        problems: One message per layer and state, such as
            ``hydro.wetlands in TX is already loading``.
    """

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


class LoadCanceledError(Exception):
    """The load was canceled from the admin page. Not a failure, so not a ``LoadError``."""


class LoadsFailedError(LoadError):
    """One or more loads in a run failed.

    Attributes:
        failed: Each failed load as ``layer:state``, such as ``hydro.wetlands:TX``.
    """

    def __init__(self, message: str, failed: Sequence[str]) -> None:
        super().__init__(message)
        self.failed = list(failed)


@dataclass(frozen=True)
class Load:
    """One source of one layer for one state, filled in for that state.

    Attributes:
        layer: The layer name, such as ``energy.pipelines``.
        state: Two-letter state code, such as ``TX``.
        url: The source link for this state.
        access_type: ``file``, ``service``, or ``share``.
        format: GDAL format name, such as ``ESRI Shapefile``.
        source_layer: Layer name inside the dataset, or ``None`` for its only layer.
        keep: Provider field to the values to keep. Empty keeps every row.
        clip_to_state: Whether to cut the data at the state line.
        file_name: For a share, the files to load, such as ``pipeline{county}.zip``.
        federal_only: Whether the load was planned from federal sources only.
    """

    layer: str
    state: str
    url: str
    access_type: str
    format: str
    source_layer: str | None
    keep: dict[str, list[str]]
    clip_to_state: bool
    file_name: str | None = None
    federal_only: bool = False


def fill(text_value: str, state: str) -> str:
    """Fill ``{state}`` and ``{fips}`` in a source value for one state.

    Args:
        text_value: A link, layer name, or keep value, such as ``tl_2026_{fips}_place.zip``.
        state: Two-letter state code, such as ``TX``.

    Returns:
        The value for that state, such as ``tl_2026_48_place.zip``.
    """
    return text_value.replace("{state}", state).replace("{fips}", STATE_FIPS[state])


def is_layer_name(layer: str) -> bool:
    """Return whether a name can be a layer, such as ``hydro.wetlands``.

    Args:
        layer: The name to check.

    Returns:
        ``True`` for a lowercase ``schema.table`` name outside ``public`` and ``staging``.
    """
    return LAYER_NAME.match(layer) is not None


def state_view_name(layer: str, state: str) -> str:
    """Return the state's view of a layer, such as ``energy.pipelines_tx``."""
    return f"{layer}_{state.lower()}"


def find_sources(
    engine: Engine | Connection, layer: str, state: str, *, federal_only: bool = False
) -> list[Source]:
    """Return the enabled sources a layer uses for a state.

    Args:
        engine: Engine for the reference database.
        layer: Layer name, such as ``hydro.wetlands``.
        state: Two-letter state code, such as ``TX``.
        federal_only: Whether to leave out the state's own sources.

    Returns:
        The layer's sources for the state, or its federal sources when it has none for
        the state or ``federal_only`` is set, in the order they were added.
    """
    is_federal = Source.state.is_(None)
    query = (
        select(Source)
        .where(
            Source.layer == layer,
            Source.is_enabled.is_(True),
            is_federal if federal_only else or_(Source.state == state, is_federal),
        )
        .order_by(Source.id)
    )
    with Session(engine) as session:
        sources = list(session.scalars(query))
    for_state = [source for source in sources if source.state == state]
    return for_state or sources


def plan_loads(
    engine: Engine | Connection, layer: str, state: str, *, federal_only: bool = False
) -> list[Load]:
    """Build the loads for one layer and state from its sources.

    Args:
        engine: Engine for the reference database, or a connection in a transaction, to
            plan several loads from one snapshot of the sources.
        layer: Layer name, such as ``boundaries.places``.
        state: Two-letter state code, such as ``TX``.
        federal_only: Whether to use only the layer's federal sources, even when the state
            has its own.

    Returns:
        One load per source, with ``{state}`` and ``{fips}`` filled in.

    Raises:
        LoadError: The layer or state is unknown, or the layer has no enabled source, or
            no enabled federal source when ``federal_only`` is set.
    """
    if not is_layer_name(layer):
        raise LoadError(f"No layer named '{layer}'")
    if state not in STATE_FIPS:
        raise LoadError(f"Unknown state code '{state}'")
    sources = find_sources(engine, layer, state, federal_only=federal_only)
    if not sources:
        kind = "federal source" if federal_only else "source"
        raise LoadError(f"No enabled {kind} for {layer} in {state}")

    return [
        Load(
            layer=layer,
            state=state,
            url=fill(source.download_url, state),
            access_type=source.access_type,
            format=source.format,
            source_layer=None if source.source_layer is None else fill(source.source_layer, state),
            keep={
                field: [fill(value, state) for value in values]
                for field, values in (source.keep or {}).items()
            },
            clip_to_state=source.clip_to_state,
            file_name=None if source.file_name is None else fill(source.file_name, state),
            federal_only=federal_only,
        )
        for source in sources
    ]


def queue_runs(engine: Engine, plans: Sequence[Sequence[Load]]) -> list[int]:
    """Record each layer and state as a ``queued`` load, and return their run ids.

    Committed right away, so every load is on the admin page, and can be canceled, before
    it has room to start.

    Args:
        engine: Engine for the reference database.
        plans: The loads for each layer and state, from ``plan_loads``.

    Returns:
        Each layer and state's run id, in the order of ``plans``.

    Raises:
        LoadAlreadyActiveError: A layer and state already has a queued or running load.
            Nothing is recorded.
    """
    with Session(engine) as session, session.begin():
        # One request at a time checks and records loads, across every API process, so two
        # requests can't both queue the same layer and state.
        session.execute(select(func.pg_advisory_xact_lock(QUEUE_LOCK_KEY)))
        active = set(
            session.execute(
                select(LoadRun.layer, LoadRun.state).where(
                    LoadRun.status.in_(("queued", "running"))
                )
            ).tuples()
        )
        asked = [(loads[0].layer, loads[0].state) for loads in plans]
        loading = [
            f"{layer} in {state} is already loading"
            for layer, state in asked
            if (layer, state) in active
        ]
        if loading:
            raise LoadAlreadyActiveError(loading)
        runs = [
            LoadRun(
                layer=loads[0].layer,
                state=loads[0].state,
                federal_only=loads[0].federal_only,
                status="queued",
            )
            for loads in plans
        ]
        session.add_all(runs)
        session.flush()
        return [run.id for run in runs]


def run_loads(
    engine: Engine, plans: Sequence[Sequence[Load]], run_ids: Sequence[int] | None = None
) -> None:
    """Run each layer and state's loads, several at once, downloading each link only once.

    ``boundaries.states`` loads run first, because loads cut at the state line read the
    state outlines. The rest then run up to ``reference_max_loads`` at once across every
    request, and up to each provider server's limit at once. A load starts only when both
    are free, so a server at its limit doesn't hold up loads for other servers. Loads
    that share a link wait while the first one downloads
    it, then read the same kept file. A link's download is deleted once every load using
    it has finished, unless one of them failed.

    A load canceled while it's queued never starts.

    Args:
        engine: Engine for the reference database.
        plans: The loads for each layer and state, from ``plan_loads``.
        run_ids: Each layer and state's queued run, from ``queue_runs``, in the order of
            ``plans``. ``None`` queues them here.

    Raises:
        LoadsFailedError: One or more loads failed. Each is recorded as ``failed``, and
            the other loads still run. The failed loads are listed in the order asked.
    """
    errors: dict[int, str] = {}
    if run_ids is None:
        run_of = queue_each(engine, plans, errors)
    else:
        run_of = {id(loads): run_id for loads, run_id in zip(plans, run_ids, strict=True)}
    queued = [loads for loads in plans if id(loads) in run_of]
    outlines = [loads for loads in queued if loads[0].layer == STATES_LAYER]
    others = [loads for loads in queued if loads[0].layer != STATES_LAYER]
    LINKS.add(queued)
    for group in (outlines, others):
        futures = [
            SCHEDULER.submit(load_hosts(loads), partial(run_plan, engine, loads, run_of[id(loads)]))
            for loads in group
        ]
        for loads, future in zip(group, futures, strict=True):
            error = future_error(future)
            if error is not None:
                errors[id(loads)] = f"{loads[0].layer} in {loads[0].state} failed: {error}"

    failed = [loads for loads in plans if id(loads) in errors]
    if failed:
        raise LoadsFailedError(
            "; ".join(errors[id(loads)] for loads in failed),
            [f"{loads[0].layer}:{loads[0].state}" for loads in failed],
        )


def queue_each(
    engine: Engine, plans: Sequence[Sequence[Load]], errors: dict[int, str]
) -> dict[int, int]:
    """Record each layer and state as a ``queued`` load, one at a time.

    A load whose row can't be recorded is logged, and its error is added to ``errors``,
    so the other loads still run.

    Args:
        engine: Engine for the reference database.
        plans: The loads for each layer and state, from ``plan_loads``.
        errors: Each failed layer and state's error, by ``id()`` of its loads. Filled in.

    Returns:
        Each recorded layer and state's run id, by ``id()`` of its loads.
    """
    run_of: dict[int, int] = {}
    for loads in plans:
        layer, state = loads[0].layer, loads[0].state
        try:
            [run_of[id(loads)]] = queue_runs(engine, [loads])
        except SQLAlchemyError as error:
            log.exception("load_not_started", layer=layer, state=state)
            errors[id(loads)] = f"{layer} in {state} failed: {readable_error(error)}"
    return run_of


def future_error(future: Future[None]) -> str | None:
    """Wait for a load and return why it failed, or ``None`` when it succeeded or was canceled."""
    error = future.exception()
    if error is None or isinstance(error, LoadCanceledError):
        return None
    return readable_error(error)


def run_plan(engine: Engine, loads: Sequence[Load], run_id: int) -> None:
    """Run one layer and state's loads, then release the links it used.

    Args:
        engine: Engine for the reference database.
        loads: The layer and state's loads, one per source.
        run_id: The load's queued ``public.load_runs`` row.

    Raises:
        LoadError: The load failed, or anything else ``run_layer`` raised.
    """
    succeeded = False
    downloaded: list[tuple[str, str]] = []
    try:
        downloaded = run_layer(engine, loads, run_id)
        succeeded = True
    finally:
        LINKS.finish(loads, downloaded, succeeded=succeeded)


def load_hosts(loads: Sequence[Load]) -> list[str]:
    """Return the provider servers a layer and state's loads read from, in name order."""
    return sorted({urlparse(load.url).hostname or "" for load in loads})


def host_limit(host: str) -> int:
    """Return how many loads run at once against a provider server."""
    return HOST_LOAD_LIMITS.get(host, settings.reference_loads_per_host)


# A queued load: every server it reads from, the work to run, and its future.
QueuedLoad = tuple[Sequence[str], Callable[[], None], Future[None]]


class LoadScheduler:
    """Start each load once the total limit and every server it reads from have room.

    Loads wait in one queue, in the order they were asked for. Whenever a load is queued
    or one finishes, the queue is read from the front, and each load that fits is started
    on its own thread. A load whose server is at its limit is skipped, so it doesn't hold
    up loads for other servers. Only running loads have a thread, so there are never more
    than ``reference_max_loads`` load threads, however many loads are queued.
    """

    def __init__(self) -> None:
        self._queue: list[QueuedLoad] = []
        self._running = 0
        self._running_on: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def submit(self, hosts: Sequence[str], work: Callable[[], None]) -> Future[None]:
        """Queue a load and return its future, starting it now if there's room.

        Args:
            hosts: Every provider server the load reads from.
            work: The load to run.

        Returns:
            The future that holds the load's result or error.
        """
        future: Future[None] = Future()
        with self._lock:
            self._queue.append((hosts, work, future))
            self._start_what_fits()
        return future

    def _fits(self, hosts: Sequence[str]) -> bool:
        """Return whether a load on these servers can start now."""
        return all(self._running_on[host] < host_limit(host) for host in hosts)

    def _start_what_fits(self) -> None:
        """Start every queued load that has room, in queue order. Holds ``_lock``."""
        waiting: list[QueuedLoad] = []
        for queued in self._queue:
            hosts, _, future = queued
            if self._running >= settings.reference_max_loads or not self._fits(hosts):
                waiting.append(queued)
                continue
            if not future.set_running_or_notify_cancel():
                continue
            self._running += 1
            for host in hosts:
                self._running_on[host] += 1
            # A daemon thread, so stopping the API doesn't wait for a load. A load stopped
            # that way is recorded as failed when the API starts again.
            threading.Thread(target=self._run, args=(queued,), daemon=True).start()
        self._queue = waiting

    def _run(self, queued: QueuedLoad) -> None:
        """Run one load, then free its room and start whatever now fits."""
        hosts, work, future = queued
        try:
            work()
        except BaseException as error:
            future.set_exception(error)
        else:
            future.set_result(None)
        finally:
            with self._lock:
                self._running -= 1
                for host in hosts:
                    self._running_on[host] -= 1
                    if not self._running_on[host]:
                        del self._running_on[host]
                self._start_what_fits()


SCHEDULER = LoadScheduler()


class KeyLocks:
    """One lock per key, created the first time the key is asked for."""

    def __init__(self) -> None:
        self._locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()

    def __call__(self, key: str) -> threading.Lock:
        """Return the key's lock."""
        with self._lock:
            return self._locks.setdefault(key, threading.Lock())


# One download at a time for each kept file, so a link shared by several loads is
# downloaded once.
download_lock = KeyLocks()


@contextmanager
def lock_or_cancel(lock: threading.Lock) -> Iterator[None]:
    """Hold a lock, waiting for it in short steps so a canceled load stops waiting.

    Args:
        lock: The lock to hold, such as a download's ``download_lock``.

    Raises:
        LoadCanceledError: The load was canceled while it waited for the lock.
    """
    while not lock.acquire(timeout=STOP_CHECK_INTERVAL):
        check_canceled()
    try:
        yield
    finally:
        lock.release()


class LinkUsers:
    """Count the running loads that use each link, across every request.

    A link's kept downloads are deleted when its last load finishes, unless one of the
    loads using it failed; then they stay for the next load to use.
    """

    def __init__(self) -> None:
        self._users: dict[str, int] = defaultdict(int)
        self._keys: dict[str, set[str]] = defaultdict(set)
        self._failed: set[str] = set()
        self._lock = threading.Lock()

    def add(self, plans: Sequence[Sequence[Load]]) -> None:
        """Count each layer and state pair as a user of its links."""
        with self._lock:
            for loads in plans:
                for url in {load.url for load in loads}:
                    self._users[url] += 1

    def finish(
        self, loads: Sequence[Load], downloaded: Sequence[tuple[str, str]], *, succeeded: bool
    ) -> None:
        """Record that a layer and state finished, and delete downloads no load needs.

        Args:
            loads: The layer and state's loads.
            downloaded: The link and download key of each file it downloaded.
            succeeded: Whether the load succeeded.
        """
        # Deleted while holding the lock, so a request can't count itself as a user and
        # find the kept file after the last-user check, just before it's deleted.
        with self._lock:
            for url, key in downloaded:
                self._keys[url].add(key)
            for url in {load.url for load in loads}:
                if not succeeded:
                    self._failed.add(url)
                self._users[url] -= 1
                if self._users[url] > 0:
                    continue
                keys = self._keys.pop(url, set())
                if url not in self._failed:
                    for key in keys:
                        delete_download(key)
                self._failed.discard(url)
                del self._users[url]


LINKS = LinkUsers()


def readable_error(error: BaseException) -> str:
    """Return the message to show for a failed load.

    A database error shows only the database's own first line, such as ``numeric field
    overflow``, without the SQL statement it ran.

    Args:
        error: What the load raised.

    Returns:
        The message to show on the admin page.
    """
    if isinstance(error, DBAPIError) and error.orig is not None:
        return str(error.orig).splitlines()[0]
    return str(error) or repr(error)


def deadline() -> float:
    """Return when the running load has to finish, or a new deadline outside a load."""
    return LOAD_DEADLINE.get() or time.monotonic() + settings.reference_load_timeout


def check_canceled() -> None:
    """Stop the running load if it was canceled.

    Raises:
        LoadCanceledError: The load's cancel event is set.
    """
    cancel = LOAD_CANCEL.get()
    if cancel is not None and cancel.is_set():
        raise LoadCanceledError("The load was canceled.")


def cancel_run(engine: Engine, run_id: int) -> bool:
    """Cancel a queued or running load.

    A queued load is recorded as ``canceled`` at once and never starts. A running load
    stops soon after, and records itself as ``canceled``.

    Args:
        engine: Engine for the reference database.
        run_id: The load's ``public.load_runs`` row.

    Returns:
        ``False`` when the load isn't queued, or isn't running in this API process.
    """
    with engine.begin() as connection:
        result = connection.execute(
            update(LoadRun)
            .where(LoadRun.id == run_id, LoadRun.status == "queued")
            .values(status="canceled", finished_at=func.now())
        )
    if result.rowcount:
        log.info("load_canceled", run_id=run_id, queued=True)
        return True
    return cancel_load(run_id)


def cancel_load(run_id: int) -> bool:
    """Cancel a load running in this API process.

    Args:
        run_id: The load's ``public.load_runs`` row.

    Returns:
        ``False`` when no load with that run id is running here, or it's already
        swapping in.
    """
    # Set under the lock, so it can't land after the load's last check before its swap.
    with RUNNING_LOADS_LOCK:
        cancel = RUNNING_LOADS.get(run_id)
        if cancel is None:
            return False
        cancel.set()
    return True


def too_long_message() -> str:
    """Return the message for a load stopped at its deadline."""
    hours: float = settings.reference_load_timeout / 3600
    return (
        f"The load took longer than {hours:g} hours and was stopped. "
        f"The provider's server may be stalled; try the load again later."
    )


class LayerRun:
    """One running load of a layer for a state: what it staged and downloaded so far.

    Attributes:
        engine: Engine for the reference database.
        run_id: The load's ``public.load_runs`` row.
        staged: Each load and the name of the table it was staged into.
        downloaded: The link and download key of each file downloaded.
        versions: Each file source's version, in order.
    """

    def __init__(self, engine: Engine, run_id: int) -> None:
        self.engine = engine
        self.run_id = run_id
        self.staged: list[tuple[Load, str]] = []
        self.downloaded: list[tuple[str, str]] = []
        self.versions: list[str] = []

    def record(self, stage_name: str, done: int | None, total: int | None) -> None:
        """Record the stage the load is in and how far along it is.

        Raises:
            LoadCanceledError: The load was canceled.
        """
        check_canceled()
        record_progress(self.engine, [self.run_id], stage_name, done, total)

    def stage_source(self, source: Load, source_dir: Path) -> None:
        """Download or open one source and stage it, or each of its county files.

        Args:
            source: One of the layer's loads.
            source_dir: Temporary folder for this source's files.

        Raises:
            LoadCanceledError: The load was canceled.
        """
        check_canceled()
        if source.access_type == "share":
            for county_load, county_dataset, key in share_datasets(source, source_dir, self.record):
                self.downloaded.append((source.url, key))
                if county_dataset is not None:
                    self.stage_dataset(county_load, county_dataset)
            return
        if source.access_type == "file":
            set_stage(self.engine, [self.run_id], "downloading")
            self.downloaded.append((source.url, source.url))
        dataset_path, version = open_dataset(source, source_dir, self.record)
        self.versions.append(version or "")
        self.stage_dataset(source, dataset_path)

    def stage_dataset(self, source: Load, dataset_path: str) -> None:
        """Copy one dataset into its own staging table.

        Args:
            source: The load the dataset belongs to.
            dataset_path: The dataset path or service address.
        """
        set_stage(self.engine, [self.run_id], "copying")
        layer_name = source.layer.replace(".", "_")
        staged_name = f"{layer_name}_{source.state.lower()}_{self.run_id}_{len(self.staged)}"
        extent = state_extent(self.engine, [source.state]) if source.clip_to_state else None
        self.staged.append((source, staged_name))
        stage(
            self.engine,
            source,
            dataset_path,
            staged_name,
            extent,
            for_stage(self.record, "copying"),
        )


def run_layer(engine: Engine, loads: Sequence[Load], run_id: int) -> list[tuple[str, str]]:
    """Download and stage each source of one layer and state, then swap them in together.

    Downloads and GDAL tools are stopped once the load has run for
    ``reference_load_timeout`` seconds, so a stalled provider can't hold a load slot.

    Args:
        engine: Engine for the reference database.
        loads: The layer and state's loads, one per source.
        run_id: The load's queued ``public.load_runs`` row.

    Returns:
        The link and download key of each file downloaded, for deleting them later. Empty
        when the load was canceled before it started.

    Raises:
        LoadError: A download, staging, or the swap failed, or the load ran past its
            deadline. The run is recorded as ``failed``, and the layer's rows are
            unchanged.
    """
    token = LOAD_DEADLINE.set(time.monotonic() + settings.reference_load_timeout)
    try:
        return run_layer_until_deadline(engine, loads, run_id)
    finally:
        LOAD_DEADLINE.reset(token)


def run_layer_until_deadline(
    engine: Engine, loads: Sequence[Load], run_id: int
) -> list[tuple[str, str]]:
    """Run ``run_layer``'s steps, with ``LOAD_DEADLINE`` already set for this load."""
    layer, state = loads[0].layer, loads[0].state
    run_log = log.bind(layer=layer, state=state, run_id=run_id)
    # Registered before the load is marked running, so a cancel always finds it.
    cancel = threading.Event()
    with RUNNING_LOADS_LOCK:
        RUNNING_LOADS[run_id] = cancel
    try:
        started = start_run(engine, run_id)
    except SQLAlchemyError as error:
        run_log.exception("load_not_started")
        with RUNNING_LOADS_LOCK:
            RUNNING_LOADS.pop(run_id, None)
        # Recorded, so the page doesn't show a queued load that no worker will run. When the
        # database is down this fails too, and the API's next start records it instead.
        try:
            finish_run(engine, run_id, status="failed", error=readable_error(error))
        except SQLAlchemyError:
            run_log.exception("load_failure_not_recorded")
        raise
    if not started:
        with RUNNING_LOADS_LOCK:
            RUNNING_LOADS.pop(run_id, None)
        run_log.info("load_skipped", reason="canceled while queued")
        return []
    run = LayerRun(engine, run_id)
    run_log.info("load_started", sources=len(loads))
    cancel_token = LOAD_CANCEL.set(cancel)
    try:
        settings.reference_work_dir.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            prefix="reference-load-", dir=settings.reference_work_dir
        ) as work_dir:
            for index, source in enumerate(loads):
                source_dir = Path(work_dir) / str(index)
                source_dir.mkdir()
                run.stage_source(source, source_dir)
        if not run.staged:
            raise LoadError(f"No source for {layer} in {state} had any data to load")
        # The last chance to cancel: once the swap starts, it finishes. The load leaves the
        # running loads under the same lock a cancel takes, so a cancel either lands before
        # this check or finds no load to cancel.
        with RUNNING_LOADS_LOCK:
            check_canceled()
            RUNNING_LOADS.pop(run_id, None)
        set_stage(engine, [run.run_id], "swapping")
        source_version = "; ".join(run.versions) or None
        with engine.begin() as connection:
            rows_loaded = swap(connection, layer, state, run.staged)
            finalize_run(
                connection,
                run.run_id,
                status="succeeded",
                source_version=source_version,
                rows_loaded=rows_loaded,
            )
        run_log.info("load_succeeded", rows_loaded=rows_loaded, source_version=source_version)
    except LoadCanceledError:
        run_log.info("load_canceled")
        try:
            finish_run(engine, run.run_id, status="canceled")
        except SQLAlchemyError:
            run_log.exception("load_cancel_not_recorded")
        raise
    except BaseException as error:
        # BaseException so Ctrl+C is recorded too, instead of leaving a 'running' row.
        # Logged first: when the database is down, recording the failure fails too.
        run_log.exception("load_failed")
        try:
            finish_run(engine, run.run_id, status="failed", error=readable_error(error))
        except SQLAlchemyError:
            run_log.exception("load_failure_not_recorded")
        raise
    finally:
        LOAD_CANCEL.reset(cancel_token)
        with RUNNING_LOADS_LOCK:
            RUNNING_LOADS.pop(run_id, None)
        try:
            drop_staged(engine, {name for _, name in run.staged})
        except SQLAlchemyError:
            run_log.exception("staging_tables_not_dropped")
    return run.downloaded


def share_file_pattern(file_name: str) -> re.Pattern[str]:
    """Return the pattern a share's file names are matched with, capturing the county.

    Args:
        file_name: The file name, such as ``pipeline{county}.zip``.

    Returns:
        A pattern such as ``pipeline(?P<county>[0-9A-Za-z]+)\\.zip``.
    """
    before, _, after = file_name.partition(COUNTY)
    county = "(?P<county>[0-9A-Za-z]+)" if COUNTY in file_name else ""
    return re.compile(f"{re.escape(before)}{county}{re.escape(after)}")


def matching_files(share: Share, file_name: str) -> list[tuple[str, str]]:
    """Return each file in a share that matches a file name, with its county code.

    Args:
        share: The open share.
        file_name: The file name, such as ``pipeline{county}.zip``.

    Returns:
        Each file name and its county, such as ``("pipeline001.zip", "001")``, by name.

    Raises:
        LoadError: No file in the share matches.
    """
    pattern = share_file_pattern(file_name)
    matches: list[tuple[str, str]] = []
    for name in sorted(share.files):
        match = pattern.fullmatch(name)
        if match is not None:
            matches.append((name, match.groupdict().get("county") or ""))
    if not matches:
        raise LoadError(f"No file in the share matches {file_name}")
    return matches


def share_key(url: str, name: str) -> str:
    """Return the download key for one file in a share."""
    return f"{url}#{name}"


def share_datasets(
    load: Load, work_dir: Path, progress: Progress | None = None
) -> Iterator[tuple[Load, str | None, str]]:
    """Download each of a share's matching files and find its layer.

    Args:
        load: A ``share`` load.
        work_dir: Temporary folder to unzip into.
        progress: Called as each file downloads, then as it's unzipped.

    Yields:
        The load with the file's county filled in, the dataset to stage or ``None``
        when the file doesn't have the layer, and the file's download key.

    Raises:
        LoadError: The share can't be read, or no file in it matches.
    """
    if load.file_name is None or load.source_layer is None:
        raise LoadError(f"A share source for {load.layer} needs a file name and a layer name")
    try:
        with open_share(load.url, DOWNLOAD_TIMEOUT) as share:
            for name, county in matching_files(share, load.file_name):
                key = share_key(load.url, name)
                downloaded = download_share_file(
                    share, key, name, for_stage(progress, "downloading")
                )
                layer_name = load.source_layer.replace(COUNTY, county)
                county_dir = work_dir / name
                county_dir.mkdir()
                dataset = find_layer(
                    downloaded, county_dir, layer_name, for_stage(progress, "unzipping")
                )
                county_load = replace(load, source_layer=None)
                yield county_load, None if dataset is None else str(dataset), key
    except ShareError as error:
        raise LoadError(str(error)) from error


def download_share_file(
    share: Share, key: str, name: str, on_progress: Counted | None = None
) -> Path:
    """Download a file from a share into the kept downloads folder, or reuse it.

    Args:
        share: The open share.
        key: The file's download key.
        name: The file name, such as ``pipeline001.zip``.
        on_progress: Called as the file arrives, and once when it's complete.

    Returns:
        Path to the kept file.
    """
    with lock_or_cancel(download_lock(key)):
        kept = kept_download(key)
        if kept.exists():
            if on_progress is not None:
                size = kept.stat().st_size
                on_progress(size, size)
            return kept

        DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
        unfinished = kept.with_suffix(".part")
        try:
            with stream_file(share, name) as response:
                write_download(response, unfinished, on_progress)
        except BaseException:
            unfinished.unlink(missing_ok=True)
            raise
        unfinished.rename(kept)
        return kept


def find_layer(
    downloaded: Path, work_dir: Path, layer_name: str, on_progress: Counted | None = None
) -> Path | None:
    """Unzip a share file and return the shapefile for a layer, if the file has it.

    Args:
        downloaded: The kept download.
        work_dir: Temporary folder to unzip into.
        layer_name: The shapefile's name without its suffix, such as ``pipe001l``.
        on_progress: Called as the zip is unzipped.

    Returns:
        Path to the shapefile, or ``None`` when the file doesn't have the layer.
    """
    unzip(downloaded, work_dir, on_progress)
    return next(work_dir.rglob(f"{layer_name}.shp"), None)


def open_dataset(
    load: Load, work_dir: Path, progress: Progress | None = None
) -> tuple[str, str | None]:
    """Return what ``ogr2ogr`` reads for a load, downloading and unzipping it when it's a file.

    Args:
        load: The load being run.
        work_dir: Temporary folder to unzip into.
        progress: Called as the download arrives, then as it's unzipped.

    Returns:
        The dataset path or service address, and the source version if known.

    Raises:
        LoadError: The download failed or holds no dataset of the source's format.
    """
    if load.access_type == "service":
        return SERVICE_PREFIXES.get(load.format, "") + load.url, None
    suffix = DATASET_SUFFIXES.get(load.format)
    if suffix is None:
        raise LoadError(f"Files in format '{load.format}' can't be loaded")
    downloaded, source_version = download(load.url, for_stage(progress, "downloading"))
    dataset = find_dataset(
        downloaded, work_dir, [suffix], load.url, for_stage(progress, "unzipping")
    )
    return str(dataset), source_version


def for_stage(progress: Progress | None, stage_name: str) -> Counted | None:
    """Turn a stage's progress reports into calls to ``progress`` with the stage's name."""
    if progress is None:
        return None
    return partial(progress, stage_name)


def kept_download(url: str) -> Path:
    """Return where a link's download is kept. The same link always gets the same file."""
    return DOWNLOADS_DIR / hashlib.sha256(url.encode()).hexdigest()


def download(url: str, on_progress: Counted | None = None) -> tuple[Path, str | None]:
    """Download a file into the kept downloads folder, or reuse it if it's already there.

    The file is written under a temporary name and renamed when it's complete, so a
    download that stops partway is never reused.

    Args:
        url: Download link.
        on_progress: Called about once a second as the download arrives, and once when
            it's complete. A kept file reports as already complete.

    Returns:
        Path to the kept file, and the source's ``Last-Modified`` (or ``ETag``) header.

    Raises:
        LoadError: The link did not return the file.
    """
    with lock_or_cancel(download_lock(url)):
        kept = kept_download(url)
        version_file = kept.with_suffix(".version")
        if kept.exists():
            if on_progress is not None:
                size = kept.stat().st_size
                on_progress(size, size)
            version = version_file.read_text() if version_file.exists() else ""
            return kept, version or None

        DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
        unfinished = kept.with_suffix(".part")
        ends = deadline()
        # No single wait for the server runs past the deadline, so a server that sends
        # nothing at all is stopped at the deadline too, not after the read timeout.
        timeout = httpx.Timeout(min(DOWNLOAD_TIMEOUT_SECONDS, max(ends - time.monotonic(), 0.1)))
        try:
            with (
                DownloadStopper() as stopper,
                httpx.Client(timeout=timeout, follow_redirects=True) as client,
                client.stream("GET", url, extensions={"trace": stopper.trace}) as response,
            ):
                if response.is_error:
                    raise LoadError(f"Download failed: HTTP {response.status_code} from {url}")
                source_version = response.headers.get("last-modified") or response.headers.get(
                    "etag"
                )
                write_download(response, unfinished, on_progress)
        except httpx.TimeoutException as error:
            unfinished.unlink(missing_ok=True)
            if time.monotonic() >= ends:
                raise LoadError(too_long_message()) from error
            raise
        except httpx.HTTPError:
            unfinished.unlink(missing_ok=True)
            # A canceled load closes the connection, which ends the request with an error.
            check_canceled()
            raise
        except BaseException:
            unfinished.unlink(missing_ok=True)
            raise

        version_file.write_text(source_version or "")
        unfinished.rename(kept)
        return kept, source_version


# The httpx trace steps that hand over a connection's socket: once it opens, and again
# once TLS starts on it.
SOCKET_EVENTS = ("connection.connect_tcp.complete", "connection.start_tls.complete")


class DownloadStopper:
    """Close a download's connection when its load is canceled.

    A provider can take minutes to send even the response headers, and nothing checks for
    a cancel while the download waits for them. Closing the connection ends that wait at
    once, with an error the download turns into ``LoadCanceledError``.

    Used as ``with DownloadStopper() as stopper:`` around the request, with
    ``stopper.trace`` as the request's ``trace`` extension, which hands it each
    connection's socket as it opens. A thread checks the load's cancel every
    ``STOP_CHECK_INTERVAL`` seconds.
    """

    def __init__(self) -> None:
        self._cancel = LOAD_CANCEL.get()
        self._sockets: list[socket.socket] = []
        self._lock = threading.Lock()
        self._finished = threading.Event()
        self._watcher = threading.Thread(target=self._watch, daemon=True)

    def __enter__(self) -> DownloadStopper:
        if self._cancel is not None:
            self._watcher.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._finished.set()
        if self._watcher.is_alive():
            self._watcher.join()

    def trace(self, event: str, info: dict[str, Any]) -> None:
        """Keep each connection's socket as it opens. Called by httpx for each step.

        For an ``https`` link the socket is kept again once TLS starts, because starting
        TLS replaces the plain socket, which can then no longer be shut down.

        Args:
            event: The step, such as ``connection.connect_tcp.complete``.
            info: The step's details. ``return_value`` is the open connection.
        """
        if event not in SOCKET_EVENTS:
            return
        connection = info.get("return_value")
        opened = None if connection is None else connection.get_extra_info("socket")
        if not isinstance(opened, socket.socket):
            return
        with self._lock:
            self._sockets.append(opened)
        if self._cancel is not None and self._cancel.is_set():
            self._close()

    def _watch(self) -> None:
        """Close the connections once the load is canceled."""
        while not self._finished.wait(STOP_CHECK_INTERVAL):
            if self._cancel is not None and self._cancel.is_set():
                self._close()
                return

    def _close(self) -> None:
        """Shut each connection down, which ends any read waiting on it."""
        with self._lock:
            for opened in self._sockets:
                with suppress(OSError):
                    opened.shutdown(socket.SHUT_RDWR)


def write_download(response: httpx.Response, path: Path, on_progress: Counted | None) -> None:
    """Write a download's body to a file as it arrives.

    Args:
        response: The open download.
        path: File to write to.
        on_progress: Called about once a second with the bytes downloaded and the total,
            and once when the download is complete.
    """
    length = response.headers.get("content-length")
    total = int(length) if length is not None and length.isdigit() else None
    reported_at = time.monotonic()
    ends = deadline()
    with path.open("wb") as file:
        for chunk in response.iter_raw():
            check_canceled()
            if time.monotonic() > ends:
                raise LoadError(too_long_message())
            file.write(chunk)
            if on_progress is not None and time.monotonic() - reported_at >= PROGRESS_INTERVAL:
                on_progress(response.num_bytes_downloaded, total)
                reported_at = time.monotonic()
    if on_progress is not None:
        on_progress(response.num_bytes_downloaded, total)


def delete_download(url: str) -> None:
    """Delete a link's kept download, if there is one."""
    kept = kept_download(url)
    kept.unlink(missing_ok=True)
    kept.with_suffix(".version").unlink(missing_ok=True)


def link_suffix(url: str) -> str:
    """Return a link's file suffix, such as ``.osm.pbf``, or an empty string."""
    return "".join(PurePosixPath(urlparse(url).path).suffixes)


def find_dataset(
    downloaded: Path,
    work_dir: Path,
    suffixes: Sequence[str],
    url: str,
    on_progress: Counted | None = None,
) -> Path:
    """Return the dataset in a download, unzipping it first when it's a zip.

    The kept download is left as it is: a zip is unzipped into ``work_dir``, and any
    other file is linked there under its link's suffix, so GDAL can tell its format.

    Args:
        downloaded: The kept download.
        work_dir: Temporary folder to unzip or link into.
        suffixes: Dataset suffixes to look for in a zip, in order, such as ``.shp``.
        url: The download link.
        on_progress: Called as the zip is unzipped, with the bytes unzipped and the total.

    Returns:
        Path to the dataset.

    Raises:
        LoadError: No dataset, or more than one, has that suffix, or the zip holds a path
            outside the folder it's unzipped into.
    """
    if not zipfile.is_zipfile(downloaded):
        linked = work_dir / f"dataset{link_suffix(url) or suffixes[0]}"
        linked.symlink_to(downloaded)
        return linked

    extracted = work_dir / "extracted"
    unzip(downloaded, extracted, on_progress)

    for suffix in suffixes:
        matches = sorted(extracted.rglob(f"*{suffix}"))
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            found = [path.name for path in matches]
            raise LoadError(f"Expected one {suffix} dataset in the download, found {found}")
    raise LoadError(f"No {' or '.join(suffixes)} dataset in the download")


def unzip(archive_path: Path, folder: Path, on_progress: Counted | None = None) -> None:
    """Unzip every file in a zip into ``folder``, reporting the bytes as they're written.

    Args:
        archive_path: The zip.
        folder: Folder to unzip into. It's created if it doesn't exist.
        on_progress: Called about once a second with the bytes unzipped and the total,
            and once when every file is unzipped.

    Raises:
        LoadError: The zip holds a path outside ``folder``, such as ``../file.shp``.
    """
    folder.mkdir(parents=True, exist_ok=True)
    inside = folder.resolve()
    with zipfile.ZipFile(archive_path) as archive:
        members = archive.infolist()
        total = sum(member.file_size for member in members)
        done = 0
        reported_at = time.monotonic()
        for member in members:
            target = (folder / member.filename).resolve()
            if not target.is_relative_to(inside):
                raise LoadError(f"The download holds a file outside its folder: {member.filename}")
            if member.is_dir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(member) as source, target.open("wb") as destination:
                while chunk := source.read(UNZIP_CHUNK_SIZE):
                    destination.write(chunk)
                    done += len(chunk)
                    if on_progress is not None and (
                        time.monotonic() - reported_at >= PROGRESS_INTERVAL
                    ):
                        on_progress(done, total)
                        reported_at = time.monotonic()
    if on_progress is not None:
        on_progress(done, total)


def stage(
    engine: Engine,
    load: Load,
    dataset: str,
    staged_name: str,
    extent: tuple[float, float, float, float] | None = None,
    on_progress: Counted | None = None,
) -> None:
    """Copy the source layer into ``staging.<staged_name>`` as-is, reprojected to EPSG:4326.

    Field names are lowercased, and every geometry is made multipart, so points, lines,
    and polygons each have one type. Geometry keeps only X and Y, dropping any height (Z)
    or measure (M) values, because layer tables hold flat geometry. Decimal fields are
    stored as plain numbers, without the width the provider declares, because some
    providers send values wider than that.

    Args:
        engine: Engine for the reference database.
        load: The load being run.
        dataset: The dataset path or service address.
        staged_name: Name of the staging table.
        extent: West, south, east, and north edges in EPSG:4326. Only features inside
            this rectangle are staged. ``None`` stages every feature.
        on_progress: Called with the percent copied, as ``ogr2ogr`` reports it.

    Raises:
        LoadError: ``ogr2ogr`` is missing or failed.
    """
    url = engine.url
    database_password = url.password
    # make_conninfo quotes any value with spaces, such as a certificate path, the way libpq
    # reads it. The password stays out of it and goes in PGPASSWORD instead.
    tls = {name: value for name, value in url.query.items() if isinstance(value, str)}
    connection = "PG:" + make_conninfo(
        host=url.host, port=url.port or 5432, dbname=url.database, user=url.username, **tls
    )
    source_layer = [] if load.source_layer is None else [load.source_layer]
    inside = [] if extent is None else ["-spat", *map(str, extent), "-spat_srs", "EPSG:4326"]
    osm = ["-oo", f"CONFIG_FILE={OSM_CONFIG}"] if load.format == "OSM" else []
    run_gdal(
        "ogr2ogr",
        [
            "-f",
            "PostgreSQL",
            connection,
            dataset,
            *source_layer,
            "-nln",
            f"{STAGING_SCHEMA}.{staged_name}",
            "-overwrite",
            "-t_srs",
            "EPSG:4326",
            "-nlt",
            "PROMOTE_TO_MULTI",
            "-lco",
            "GEOMETRY_NAME=geom",
            "-lco",
            "FID=ogc_fid",
            "-lco",
            "SPATIAL_INDEX=NONE",
            "-lco",
            "PRECISION=NO",
            "-dim",
            "XY",
            # GDAL's own layer metadata isn't needed, and saving it can create the
            # ogr_system_tables schema, which two loads staging at once both try to create.
            "--config",
            "OGR_PG_ENABLE_METADATA",
            "NO",
            *osm,
            *inside,
        ],
        password=None if database_password is None else SecretStr(database_password),
        on_progress=on_progress,
    )


# How many times GDAL asks again when a provider's server answers with a temporary
# error (429, 502, 503, or 504), and how many seconds it waits before the first retry.
HTTP_RETRIES = "3"
HTTP_RETRY_DELAY = "10"

# GDAL cancels a web request that can't connect in this many seconds, or that averages
# under GDAL_LOW_SPEED_LIMIT bytes a second over GDAL_LOW_SPEED_TIME seconds.
GDAL_CONNECT_TIMEOUT = "60"
GDAL_LOW_SPEED_TIME = "300"
GDAL_LOW_SPEED_LIMIT = "1"

# GDAL error lines that are never the reason a load failed.
GDAL_NOISE = ("cannot open shared object file",)

# Errors with a known cause, and what to tell people instead.
GDAL_EXPLANATIONS: list[tuple[tuple[str, ...], str]] = [
    (
        ("reset by server", "Connection reset", "Operation timed out"),
        "The provider's server dropped the connection partway through. "
        "This is usually temporary; try the load again later.",
    ),
    (
        # curl prints "Connection timed out" only while it is still connecting, so the
        # server never answered.
        ("Failed to connect", "Could not connect", "Couldn't connect", "Connection timed out"),
        "The provider's server didn't answer. The site may be down; try the load again later.",
    ),
    (
        ("Could not resolve host", "Couldn't resolve host"),
        "The provider's server couldn't be found. Check the link, or try again later.",
    ),
    (
        ("HTTP error code : 5", "HTTP error code: 5"),
        "The provider's server had an error. This is usually temporary; try the load again later.",
    ),
    (
        ("not recognized as being in a supported file format", "Unable to open datasource"),
        "The link didn't give data that can be read. Open it with Check link to see what "
        "it returns.",
    ),
]


def run_gdal(
    tool: str,
    arguments: list[str],
    *,
    password: SecretStr | None = None,
    on_progress: Counted | None = None,
) -> str:
    """Run a GDAL command-line tool and return what it printed.

    Web requests are retried when the provider's server answers with a temporary error.

    Args:
        tool: ``ogr2ogr`` or ``ogrinfo``.
        arguments: Everything after the tool name on the command line.
        password: PostgreSQL password, passed in the environment so it never shows in
            the process list. It stays a ``SecretStr`` until that line, so it prints as
            ``**********`` anywhere else.
        on_progress: Called with the percent done, read from the tool's own ``-progress``
            output (``0...10...20``) as it prints it.

    Returns:
        The tool's standard output.

    Raises:
        LoadError: The tool is not installed, exited with an error, or ran past the load's
            deadline.
        LoadCanceledError: The load was canceled while the tool ran.
    """
    executable = shutil.which(tool)
    if executable is None:
        raise LoadError(f"{tool} was not found. Install GDAL on this machine.")

    environment = {
        **os.environ,
        "PGPASSWORD": password.get_secret_value() if password else "",
        "GDAL_HTTP_MAX_RETRY": HTTP_RETRIES,
        "GDAL_HTTP_RETRY_DELAY": HTTP_RETRY_DELAY,
        "GDAL_HTTP_CONNECTTIMEOUT": GDAL_CONNECT_TIMEOUT,
        "GDAL_HTTP_LOW_SPEED_TIME": GDAL_LOW_SPEED_TIME,
        "GDAL_HTTP_LOW_SPEED_LIMIT": GDAL_LOW_SPEED_LIMIT,
    }
    seconds_left = deadline() - time.monotonic()
    if seconds_left <= 0:
        raise LoadError(too_long_message())
    progress = [] if on_progress is None else ["-progress"]

    # Output goes to files, so a tool that prints a lot can't fill a pipe and stop.
    with tempfile.TemporaryFile() as output, tempfile.TemporaryFile() as errors:
        process: subprocess.Popen[bytes] = subprocess.Popen(  # noqa: S603
            [executable, *arguments, *progress],
            env=environment,
            stdout=subprocess.PIPE if on_progress is not None else output,
            stderr=errors,
            bufsize=0,
            start_new_session=True,
        )
        # Stops the tool when the load is canceled or reaches its deadline. Its output then
        # ends, so reading its progress stops too.
        with ToolStopper(process, seconds_left) as stopper:
            if on_progress is not None and process.stdout is not None:
                printed = read_progress(process.stdout, on_progress)
            exit_code = process.wait()
        if on_progress is None:
            output.seek(0)
            printed = output.read().decode(errors="replace")
        errors.seek(0)
        error_text = errors.read().decode(errors="replace")
    stopper.raise_if_stopped()
    if exit_code != 0:
        raise LoadError(explain_gdal_error(error_text))
    return printed


def stop_process(process: subprocess.Popen[bytes]) -> None:
    """Stop a GDAL tool and anything it started."""
    with suppress(ProcessLookupError):
        os.killpg(process.pid, signal.SIGKILL)


class ToolStopper:
    """Stop a running GDAL tool, and anything it started, when its load is canceled or due.

    Used as ``with ToolStopper(process, seconds_left):`` around waiting for the tool. A
    thread checks the load's cancel and deadline every ``STOP_CHECK_INTERVAL`` seconds.
    Leaving the block also stops the tool if it's still running, such as when a progress
    report finds the load canceled.

    Attributes:
        process: The running tool.
        canceled: Set when the tool was stopped because the load was canceled.
        timed_out: Set when the tool was stopped at the load's deadline.
    """

    def __init__(self, process: subprocess.Popen[bytes], seconds_left: float) -> None:
        self.process = process
        self.canceled = threading.Event()
        self.timed_out = threading.Event()
        self._cancel = LOAD_CANCEL.get()
        self._ends = time.monotonic() + seconds_left
        self._finished = threading.Event()
        self._watcher = threading.Thread(target=self._watch, daemon=True)

    def __enter__(self) -> ToolStopper:
        self._watcher.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._finished.set()
        self._watcher.join()
        if self.process.poll() is None:
            stop_process(self.process)
            self.process.wait()

    def _watch(self) -> None:
        """Stop the tool once the load is canceled or reaches its deadline."""
        while not self._finished.wait(
            min(STOP_CHECK_INTERVAL, max(self._ends - time.monotonic(), 0))
        ):
            if self._cancel is not None and self._cancel.is_set():
                self.canceled.set()
            elif time.monotonic() >= self._ends:
                self.timed_out.set()
            else:
                continue
            stop_process(self.process)
            return

    def raise_if_stopped(self) -> None:
        """Raise the reason the tool was stopped, if it was.

        Raises:
            LoadCanceledError: The load was canceled.
            LoadError: The load reached its deadline.
        """
        if self.canceled.is_set():
            raise LoadCanceledError("The load was canceled.")
        if self.timed_out.is_set():
            raise LoadError(too_long_message())


def explain_gdal_error(stderr: str) -> str:
    """Turn what a GDAL tool printed when it failed into a message people can read.

    GDAL lists every driver it tried and warns about libraries it didn't need, so only
    its ``ERROR`` lines are kept. Errors with a known cause are explained in plain words.

    Args:
        stderr: What the tool printed to standard error.

    Returns:
        The message to show on the admin page.
    """
    errors = [
        line.split(":", 1)[1].strip()
        for line in stderr.splitlines()
        if line.startswith("ERROR") and ":" in line
    ]
    errors = [
        error.split(" with the following drivers")[0]
        for error in errors
        if not any(noise in error for noise in GDAL_NOISE)
    ]
    message = " ".join(errors)
    for causes, explanation in GDAL_EXPLANATIONS:
        if any(cause in message for cause in causes):
            return explanation
    return message or stderr.strip() or "The GDAL tool failed without saying why."


def read_progress(output: IO[bytes], on_progress: Counted) -> str:
    """Read a GDAL tool's ``-progress`` output as it prints, reporting each percent.

    The tool prints ``0...10...20...`` up to ``100 - done.``, one number at a time.

    Args:
        output: The tool's standard output.
        on_progress: Called with each percent and a total of 100.

    Returns:
        Everything the tool printed.
    """
    printed: list[str] = []
    number = ""
    while character := output.read(1).decode(errors="replace"):
        printed.append(character)
        if character.isdigit():
            number += character
        elif number:
            on_progress(min(int(number), 100), 100)
            number = ""
    if number:
        on_progress(min(int(number), 100), 100)
    return "".join(printed)


def state_extent(engine: Engine, states: Sequence[str]) -> tuple[float, float, float, float] | None:
    """Return the rectangle around the given states' outlines, from ``boundaries.states``.

    Args:
        engine: Engine for the reference database.
        states: Two-letter state codes.

    Returns:
        West, south, east, and north edges in EPSG:4326, or ``None`` when none of the
        states' outlines are loaded.
    """
    if not inspect(engine).has_table("states", schema="boundaries"):
        return None
    extent = func.ST_Extent(STATES.c.geom)
    query = select(
        func.ST_XMin(extent), func.ST_YMin(extent), func.ST_XMax(extent), func.ST_YMax(extent)
    ).where(STATES.c.state.in_(states))
    with engine.connect() as connection:
        west, south, east, north = connection.execute(query).one()
    if west is None:
        return None
    return float(west), float(south), float(east), float(north)


def layer_column_name(field: str) -> str:
    """Return the layer column for a staged field, such as ``source_state`` for ``state``."""
    return f"source_{field}" if field in FRAMEWORK_COLUMNS else field


def layer_table(connection: Connection, layer: str) -> Table:
    """Return a layer's table, creating it with its framework columns the first time.

    Args:
        connection: Connection with an open transaction on the reference database.
        layer: Layer name, such as ``energy.pipelines``.

    Returns:
        The table, as it is in the database.

    Raises:
        LoadError: The layer's schema doesn't exist.
    """
    schema, name = layer.split(".")
    if schema not in inspect(connection).get_schema_names():
        raise LoadError(f"There is no {schema} schema for {layer}")
    new = Table(
        name,
        MetaData(),
        Column("id", BigInteger, Identity(), primary_key=True),
        Column("state", Text, nullable=False),
        Column("geom", Geometry("GEOMETRY", srid=4326, spatial_index=False)),
        Index(f"{name}_state_idx", "state"),
        Index(f"{name}_geom_idx", "geom", postgresql_using="gist"),
        schema=schema,
    )
    new.create(connection, checkfirst=True)
    return Table(name, MetaData(), schema=schema, autoload_with=connection)


def add_columns(connection: Connection, table: Table, staged: Sequence[Table]) -> Table:
    """Add each staged field the layer table doesn't have yet, as a column of the same type.

    Args:
        connection: Connection with an open transaction on the reference database.
        table: The layer table.
        staged: The staged tables being swapped in.

    Returns:
        The layer table with its new columns.
    """
    operations = Operations(MigrationContext.configure(connection))
    added = False
    for staged_table in staged:
        for field in staged_table.c:
            name = layer_column_name(field.name)
            if field.name in STAGING_COLUMNS or name in table.c:
                continue
            operations.add_column(table.name, Column(name, field.type), schema=table.schema)
            table.append_column(Column(name, field.type))
            added = True
    if not added:
        return table
    return Table(table.name, MetaData(), schema=table.schema, autoload_with=connection)


def staged_rows(
    load: Load, staged: Table, table: Table
) -> tuple[list[str], Select[tuple[Any, ...]]]:
    """Select a staged source's rows for the layer table, kept and cut as its source says.

    Args:
        load: The load the rows were staged for.
        staged: The staging table.
        table: The layer table.

    Returns:
        The layer columns to insert into, and the rows in that column order.

    Raises:
        LoadError: A field the source keeps rows by is missing.
    """
    keep = {field.lower(): values for field, values in load.keep.items()}
    missing = [field for field in keep if field not in staged.c]
    if missing:
        raise LoadError(
            f"A source for {load.layer} has no fields {missing}. "
            f"The provider may have renamed them; the layer was not touched."
        )
    kept: list[ColumnElement[bool]] = [
        staged.c[field].in_(values) for field, values in keep.items()
    ]
    fields = [field for field in staged.c if field.name not in STAGING_COLUMNS]
    names = [layer_column_name(field.name) for field in fields]
    values = [cast(field, table.c[name].type) for field, name in zip(fields, names, strict=True)]

    if "geom" not in staged.c:
        rows = select(literal(load.state), *values, literal(None)).where(*kept)
        return ["state", *names, "geom"], rows
    if not load.clip_to_state:
        rows = select(literal(load.state), *values, staged.c.geom).where(*kept)
        return ["state", *names, "geom"], rows

    cut = func.ST_Multi(
        func.ST_CollectionExtract(
            func.ST_Intersection(staged.c.geom, STATES.c.geom),
            func.ST_Dimension(staged.c.geom) + 1,
        )
    )
    inside = (
        select(literal(load.state).label("state"), *values, cut.label("geom"))
        .select_from(staged.join(STATES, func.ST_Intersects(staged.c.geom, STATES.c.geom)))
        .where(STATES.c.state == load.state, *kept)
        .subquery()
    )
    return ["state", *names, "geom"], select(*inside.c).where(
        func.ST_IsEmpty(inside.c.geom).is_(False)
    )


def swap(connection: Connection, layer: str, state: str, staged: Sequence[tuple[Load, str]]) -> int:
    """Replace the state's rows in a layer with its staged sources, in the caller's transaction.

    The layer table is created the first time, and any new provider field is added as a
    column. The state's view, such as ``energy.pipelines_tx``, is created or replaced.

    Args:
        connection: Open transaction for the swap and success record.
        layer: Layer name, such as ``energy.pipelines``.
        state: Two-letter state code, such as ``TX``.
        staged: Each load and the name of the table it was staged into.

    Returns:
        Number of rows loaded.

    Raises:
        LoadError: A kept field is missing, or the state's outline is needed and not
            loaded.
    """
    # One swap of a layer at a time, so two states loading at once don't both create
    # the table or add the same column. Released when the transaction ends.
    connection.execute(select(func.pg_advisory_xact_lock(func.hashtext(layer))))
    staged_tables = [
        Table(name, MetaData(), schema=STAGING_SCHEMA, autoload_with=connection)
        for _, name in staged
    ]
    if any(load.clip_to_state for load, _ in staged) and not has_outline(connection, state):
        raise LoadError(
            f"{layer} is cut at the state line. "
            f"Load {STATES.schema}.{STATES.name} for {state} first."
        )
    table = add_columns(connection, layer_table(connection, layer), staged_tables)

    in_state = table.c.state == state
    connection.execute(delete(table).where(in_state))
    for (load, _), staged_table in zip(staged, staged_tables, strict=True):
        columns, rows = staged_rows(load, staged_table, table)
        connection.execute(insert(table).from_select(columns, rows))

    view_schema, view_name = state_view_name(layer, state).split(".")
    view = Table(view_name, MetaData(), schema=view_schema)
    connection.execute(DropView(view, if_exists=True))
    connection.execute(CreateView(select(table).where(in_state), view_name, schema=view_schema))
    rows_loaded = connection.scalar(select(func.count()).select_from(table).where(in_state))
    return rows_loaded or 0


def has_outline(connection: Connection, state: str) -> bool:
    """Return whether ``boundaries.states`` holds the state's outline."""
    if not inspect(connection).has_table("states", schema="boundaries"):
        return False
    count = connection.scalar(
        select(func.count()).select_from(STATES).where(STATES.c.state == state)
    )
    return bool(count)


def drop_staged(engine: Engine, staged_names: set[str]) -> None:
    """Drop the given staging tables.

    Args:
        engine: Engine for the reference database.
        staged_names: Names of the staging tables.
    """
    with engine.begin() as connection:
        for name in staged_names:
            Table(name, MetaData(), schema=STAGING_SCHEMA).drop(connection, checkfirst=True)


def start_run(engine: Engine, run_id: int) -> bool:
    """Record a queued load as ``running``, from now. Committed right away so it's visible.

    Args:
        engine: Engine for the reference database.
        run_id: The load's ``public.load_runs`` row.

    Returns:
        ``False`` when the load is no longer queued, because it was canceled.
    """
    with engine.begin() as connection:
        result = connection.execute(
            update(LoadRun)
            .where(LoadRun.id == run_id, LoadRun.status == "queued")
            .values(status="running", started_at=func.now())
        )
    return bool(result.rowcount)


def set_stage(engine: Engine, run_ids: Sequence[int], stage_name: str) -> None:
    """Record the stage the given running loads are in, with no progress yet."""
    with engine.begin() as connection:
        connection.execute(
            update(LoadRun)
            .where(LoadRun.id.in_(run_ids), LoadRun.status == "running")
            .values(stage=stage_name, progress_done=None, progress_total=None)
        )


def record_progress(
    engine: Engine, run_ids: Sequence[int], stage_name: str, done: int | None, total: int | None
) -> None:
    """Record the stage the given running loads are in and how far along it is."""
    with engine.begin() as connection:
        connection.execute(
            update(LoadRun)
            .where(LoadRun.id.in_(run_ids), LoadRun.status == "running")
            .values(stage=stage_name, progress_done=done, progress_total=total)
        )


def fail_interrupted_runs(engine: Engine) -> int:
    """Record loads still ``queued`` or ``running`` as failed. Run when the API starts.

    A load runs inside the API, so one still ``queued`` or ``running`` when the API starts
    was stopped by the API stopping. Its layer rows were not changed.

    Args:
        engine: Engine for the reference database.

    Returns:
        How many loads were recorded as failed.
    """
    with engine.begin() as connection:
        result = connection.execute(
            update(LoadRun)
            .where(LoadRun.status.in_(("queued", "running")))
            .values(
                status="failed",
                stage=None,
                progress_done=None,
                progress_total=None,
                error="The API restarted during this load.",
                finished_at=func.now(),
            )
        )
    if result.rowcount:
        log.warning("interrupted_loads_failed", count=result.rowcount)
    return result.rowcount


def finish_run(
    engine: Engine,
    run_id: int,
    *,
    status: str,
    error: str | None = None,
) -> None:
    """Record a failed or canceled load once its work has stopped."""
    with engine.begin() as connection:
        finalize_run(connection, run_id, status=status, error=error)


def finalize_run(
    connection: Connection,
    run_id: int,
    *,
    status: str,
    source_version: str | None = None,
    rows_loaded: int | None = None,
    error: str | None = None,
) -> None:
    """Record the outcome inside the caller's transaction."""
    result = connection.execute(
        update(LoadRun)
        # A disconnect during commit can leave the client unsure whether the swap and
        # its success row committed. A later failure update must preserve a terminal row.
        .where(LoadRun.id == run_id, LoadRun.status.in_(("queued", "running")))
        .values(
            status=status,
            stage=None,
            progress_done=None,
            progress_total=None,
            source_version=source_version,
            rows_loaded=rows_loaded,
            error=error,
            finished_at=func.clock_timestamp(),
        )
    )
    if status == "succeeded" and result.rowcount != 1:
        raise LoadError("The load run changed before the replacement data could be committed.")


@dataclass(frozen=True)
class SourceLayer:
    """One layer found inside a dataset.

    Attributes:
        name: The layer's name, such as ``TX_Wetlands``.
        fields: The layer's field names, as the provider spells them.
    """

    name: str
    fields: list[str]


@dataclass(frozen=True)
class CheckedLink:
    """What a source link holds.

    Attributes:
        format: GDAL format name, such as ``GPKG``.
        layers: Every layer in the dataset, with its fields.
    """

    format: str
    layers: list[SourceLayer]


def check_link(
    layer: str,
    state: str,
    url: str,
    access_type: str,
    format_: str,
    *,
    file_name: str | None = None,
    progress: Progress | None = None,
) -> CheckedLink:
    """Open a source link with ``ogrinfo`` and list its layers and fields.

    A file link is downloaded into the kept downloads folder, where the load finds it. A
    share is checked with its first matching file.

    Args:
        layer: Layer name, such as ``boundaries.places``.
        state: Two-letter state code used to fill ``{state}`` and ``{fips}``.
        url: The link, which may hold ``{state}`` and ``{fips}``.
        access_type: ``file``, ``service``, or ``share``.
        format_: GDAL format name, such as ``ESRIJSON``.
        file_name: For a share, the files to load, such as ``pipeline{county}.zip``.
        progress: Called as the file downloads, then as it's unzipped, then with
            ``reading`` while the fields are read.

    Returns:
        The format and the layers with their fields.

    Raises:
        LoadError: The layer or state is unknown, or the link can't be opened.
    """
    if not is_layer_name(layer):
        raise LoadError(f"No layer named '{layer}'")
    if state not in STATE_FIPS:
        raise LoadError(f"Unknown state code '{state}'")

    filled_url = fill(url, state)
    settings.reference_work_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(
        prefix="reference-check-", dir=settings.reference_work_dir
    ) as work_dir:
        if access_type == "service":
            dataset = SERVICE_PREFIXES.get(format_, "") + filled_url
        elif access_type == "share":
            dataset = str(
                check_share_file(filled_url, fill(file_name or "", state), Path(work_dir), progress)
            )
        else:
            downloaded, _ = download(filled_url, for_stage(progress, "downloading"))
            found = find_dataset(
                downloaded,
                Path(work_dir),
                list(DATASET_SUFFIXES.values()),
                filled_url,
                for_stage(progress, "unzipping"),
            )
            dataset = str(found)
        if progress is not None:
            progress("reading", None, None)
        info: dict[str, Any] = json.loads(run_gdal("ogrinfo", ["-json", "-so", "-al", dataset]))

    return CheckedLink(
        format=info.get("driverShortName", ""),
        layers=[
            SourceLayer(
                name=item["name"], fields=[field["name"] for field in item.get("fields", [])]
            )
            for item in info.get("layers", [])
        ],
    )


def check_share_file(url: str, file_name: str, work_dir: Path, progress: Progress | None) -> Path:
    """Download and unzip a share's first matching file, for Check link.

    Args:
        url: The share page.
        file_name: The files to load, such as ``pipeline{county}.zip``.
        work_dir: Temporary folder to unzip into.
        progress: Called as the file downloads, then as it's unzipped.

    Returns:
        The folder the file was unzipped into, which ``ogrinfo`` reads as one dataset.

    Raises:
        LoadError: The share can't be read, or no file in it matches.
    """
    if not file_name:
        raise LoadError("A share link needs a file name, such as pipeline{county}.zip")
    try:
        with open_share(url, DOWNLOAD_TIMEOUT) as share:
            name, _ = matching_files(share, file_name)[0]
            downloaded = download_share_file(
                share, share_key(url, name), name, for_stage(progress, "downloading")
            )
    except ShareError as error:
        raise LoadError(str(error)) from error
    folder = work_dir / "share"
    unzip(downloaded, folder, for_stage(progress, "unzipping"))
    return folder


def current_version(url: str) -> tuple[str | None, str | None]:
    """Ask a link for its current version without downloading the file.

    Only the response headers are read; the file itself is not downloaded.

    Args:
        url: Download link.

    Returns:
        The ``Last-Modified`` (or ``ETag``) header, and the reason it couldn't be read.
    """
    try:
        with httpx.stream("GET", url, follow_redirects=True, timeout=DOWNLOAD_TIMEOUT) as response:
            if response.is_error:
                return None, f"HTTP {response.status_code} from {url}"
            return response.headers.get("last-modified") or response.headers.get("etag"), None
    except httpx.HTTPError as error:
        return None, str(error) or repr(error)


def source_check(
    layer: str,
    state: str,
    loaded_version: str | None,
    sources: Sequence[Source],
    versions: dict[str, tuple[str | None, str | None, datetime]],
) -> dict[str, Any]:
    """Ask one layer and state's file sources for their versions, as a ``source_checks`` row.

    Args:
        layer: Layer name, such as ``hydro.wetlands``.
        state: Two-letter state code, such as ``TX``.
        loaded_version: The source version of the layer's last successful load.
        sources: The sources the layer would load from now, the same way as last time.
        versions: Each link's answer so far and when it was asked, so a link is asked once.
            Filled in here.

    Returns:
        The row to insert into ``public.source_checks``. ``checked_at`` is when the first of
        its links was asked.
    """
    asked_at: list[datetime] = []
    current: list[str] = []
    errors: list[str] = []
    for source in sources:
        # Like the load's own version list: nothing for a share, an empty entry for a service.
        if source.access_type == "share":
            continue
        if source.access_type != "file":
            current.append("")
            continue
        url = fill(source.download_url, state)
        if url not in versions:
            asking = datetime.now(UTC)
            versions[url] = (*current_version(url), asking)
        version, error, asked = versions[url]
        asked_at.append(asked)
        current.append(version or "")
        if error is not None:
            errors.append(error)
    version_text = "; ".join(current) or None
    return {
        "layer": layer,
        "state": state,
        "source_version": version_text,
        "update_available": not errors and version_text != loaded_version,
        "error": "; ".join(errors) or None,
        "checked_at": min(asked_at),
    }


def links_to_check(sources: Sequence[Source]) -> list[tuple[int, str, str]]:
    """Return what a change check reads from a load's sources, or nothing without a file."""
    if not any(source.access_type == "file" for source in sources):
        return []
    return [(source.id, source.access_type, source.download_url) for source in sources]


def check_sources(engine: Engine, *, progress: SourcesProgress | None = None) -> int:
    """Ask each loaded layer's sources whether their files changed since the last load.

    Every layer and state with a successful load is checked against the sources it would
    load from now: only the federal ones when its last load was federal-only. A link is
    asked once, even when several layers or states share it. Each answer is recorded in
    ``public.source_checks``. Web services and shares have no file version, so a layer
    with no file source is not checked, and its earlier results no longer count.

    Two checks can overlap, and sources can be edited meanwhile. A check saves with
    ``public.sources`` locked against edits and other checks' saves, and drops a result whose
    sources changed since they were asked. Of two saved results, the one asked later counts.

    Args:
        engine: Engine for the reference database.
        progress: Called before each layer and state is checked, with how many are
            checked so far, how many there are, and the layer and state.

    Returns:
        How many layers and states have a saved result from this check.
    """
    query = (
        select(LoadRun)
        .where(LoadRun.status == "succeeded")
        .ext(distinct_on(LoadRun.layer, LoadRun.state))
        .order_by(
            LoadRun.layer,
            LoadRun.state,
            func.coalesce(LoadRun.finished_at, LoadRun.started_at).desc(),
            LoadRun.id.desc(),
        )
    )
    with Session(engine) as session:
        loaded = list(session.scalars(query))

    to_check: list[tuple[str, str, str | None, list[Source]]] = []
    asked: list[tuple[int, list[tuple[int, str, str]]]] = []
    for run in loaded:
        sources = find_sources(engine, run.layer, run.state, federal_only=run.federal_only)
        if links := links_to_check(sources):
            to_check.append((run.layer, run.state, run.source_version, sources))
            asked.append((run.id, links))

    versions: dict[str, tuple[str | None, str | None, datetime]] = {}
    checks: list[dict[str, Any]] = []
    for checked, (layer, state, loaded_version, sources) in enumerate(to_check):
        if progress is not None:
            progress(checked, len(to_check), layer, state)
        checks.append(source_check(layer, state, loaded_version, sources, versions))

    with engine.begin() as connection:
        connection.execute(text("LOCK TABLE public.sources IN SHARE ROW EXCLUSIVE MODE"))
        links_now = {
            run.id: links_to_check(
                find_sources(connection, run.layer, run.state, federal_only=run.federal_only)
            )
            for run in loaded
        }
        no_file = [run_id for run_id, links in links_now.items() if not links]
        connection.execute(
            update(SourceCheck).where(SourceCheck.load_run_id.in_(no_file)).values(load_run_id=None)
        )
        checks = [
            {**check, "load_run_id": run_id}
            for check, (run_id, links) in zip(checks, asked, strict=True)
            if links == links_now[run_id]
        ]
        if checks:
            connection.execute(insert(SourceCheck), checks)
    log.info(
        "sources_checked",
        checked=len(checks),
        updates=sum(check["update_available"] for check in checks),
        errors=sum(check["error"] is not None for check in checks),
    )
    return len(checks)
