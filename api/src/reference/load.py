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

import errno
import hashlib
import json
import lzma
import math
import os
import random
import re
import shutil
import signal
import socket
import ssl
import subprocess
import tempfile
import threading
import time
import traceback
import zipfile
import zlib
from collections import defaultdict
from collections.abc import Callable, Iterator, Sequence
from compression.zstd import ZstdError
from concurrent.futures import Future
from contextlib import ExitStack, contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from functools import partial
from pathlib import Path, PurePosixPath
from typing import IO, Any
from urllib.parse import urlparse

import httpx
import structlog
from alembic.migration import MigrationContext
from alembic.operations import Operations
from geoalchemy2 import Geometry
from prometheus_client import Counter, Gauge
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
    and_,
    case,
    cast,
    delete,
    func,
    insert,
    inspect,
    literal,
    not_,
    or_,
    select,
    update,
)
from sqlalchemy import column as sql_column
from sqlalchemy import table as sql_table
from sqlalchemy.dialects.postgresql import aggregate_order_by, distinct_on
from sqlalchemy.exc import DBAPIError, OperationalError, SQLAlchemyError, TimeoutError
from sqlalchemy.orm import Session
from sqlalchemy.schema import CreateView, DropView

from src.core.config import settings
from src.reference.models.public import LoadRun, Source, SourceCheck
from src.reference.share import Share, ShareError, open_share, stream_file
from src.reference.state_codes import STATE_FIPS

log = structlog.get_logger(__name__)

LOADS_RUNNING = Gauge("atlas_loads_running", "Reference loads occupying scheduler slots.")
LOADS_QUEUED = Gauge("atlas_loads_queued", "Reference loads waiting in the scheduler queue.")
LOADS_FINISHED = Counter(
    "atlas_loads_finished", "Reference loads recorded as finished.", ["status", "layer"]
)

STAGING_SCHEMA = "staging"

# Connect and read timeouts. Read is per chunk, so large downloads are not cut off. A
# server that keeps sending a little at a time is stopped by the load's deadline instead.
DOWNLOAD_TIMEOUT_SECONDS = 60.0
FILE_REQUEST_HEADERS = {"Accept-Encoding": "identity"}
DOWNLOAD_ATTEMPTS = 4
MAX_RETRY_DELAY = 120
RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}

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

    def __init__(self, message: str, *, category: str = "invalid_source_definition") -> None:
        super().__init__(message)
        self.category = category


class LoadDeadlineError(LoadError):
    def __init__(self, message: str) -> None:
        super().__init__(message, category="load_deadline_exceeded")


class ProviderRequestError(LoadError):
    def __init__(self, error: httpx.HTTPError) -> None:
        self.status: int | None = None
        if isinstance(error, httpx.HTTPStatusError):
            self.status = error.response.status_code
            category, message = provider_status(self.status)
            message = f"{message} (HTTP {self.status})."
        elif isinstance(error, httpx.TimeoutException):
            category, message = "provider_timeout", "The provider request timed out."
        elif isinstance(error, (httpx.UnsupportedProtocol, httpx.LocalProtocolError)):
            category = "invalid_source_definition"
            message = "The provider URL could not be used. Check the source link."
        elif isinstance(error, (httpx.DecodingError, httpx.TooManyRedirects)):
            category = "invalid_source_response"
            message = "The provider returned an unreadable response."
        else:
            category = "connection_failure"
            message = "The provider connection failed. Check connectivity and TLS settings."
        super().__init__(message, category=category)


def provider_status(status: int) -> tuple[str, str]:
    if status in {401, 403}:
        return "authorization_failure", "The provider denied access. Check the access requirements"
    if status == 429:
        return "rate_limited", "The provider is rate limiting requests. Try again later"
    if status in {408, 504}:
        return "provider_timeout", "The provider request timed out"
    if status >= 500:
        return "provider_unavailable", "The provider returned a server error. Try again later"
    return "invalid_source_definition", "The provider rejected the request. Check the source link"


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


class LoadOutcomeUnknownError(LoadError):
    """The database could not confirm how a run ended."""

    def __init__(self, message: str) -> None:
        super().__init__(message, category="load_outcome_unknown")


class LoadsFailedError(LoadError):
    """One or more loads in a run failed.

    Attributes:
        failed: Each failed load as ``layer:state``, such as ``hydro.wetlands:TX``.
    """

    def __init__(self, message: str, failed: Sequence[str], *, unknown: Sequence[str] = ()) -> None:
        super().__init__(message)
        self.failed = list(failed)
        self.unknown = list(unknown)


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
        source_signature: Fingerprint of the effective source settings captured at planning.
        federal_only: Whether the load was planned from federal sources only.
        is_heavy: Whether this source counts toward the heavy load limit.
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
    source_signature: str | None = None
    federal_only: bool = False
    is_heavy: bool = False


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


def source_signature() -> ColumnElement[str]:
    """Fingerprint the settings used to retrieve and load a source."""
    settings_text = cast(
        func.jsonb_build_array(
            Source.id,
            Source.download_url,
            Source.access_type,
            Source.format,
            Source.source_layer,
            Source.file_name,
            Source.keep,
            Source.clip_to_state,
        ),
        Text,
    )
    return func.encode(func.sha256(func.convert_to(settings_text, "UTF8")), "hex")


def current_source_signature(
    layer: ColumnElement[str],
    state: ColumnElement[str],
    federal_only: ColumnElement[bool],
    *,
    require_file: bool = False,
) -> ColumnElement[str]:
    """Fingerprint the effective ordered source set.

    The state's own sources override the federal ones, unless ``federal_only`` is true.
    """
    signatures = func.string_agg(source_signature(), aggregate_order_by(literal(","), Source.id))
    state_match = and_(Source.state == state, not_(federal_only))
    federal_match = Source.state.is_(None)
    state_signature: ColumnElement[str] = signatures.filter(state_match)
    federal_signature: ColumnElement[str] = signatures.filter(federal_match)
    if require_file:
        file_source = Source.access_type == "file"
        state_signature = case((func.count().filter(state_match, file_source) > 0, state_signature))
        federal_signature = case(
            (func.count().filter(federal_match, file_source) > 0, federal_signature)
        )
    return (
        select(
            case((func.count().filter(state_match) > 0, state_signature), else_=federal_signature)
        )
        .where(
            Source.layer == layer,
            Source.is_enabled.is_(True),
            or_(Source.state == state, Source.state.is_(None)),
        )
        .correlate_except(Source)
        .scalar_subquery()
    )


def find_sources_with_signature(
    engine: Engine | Connection, layer: str, state: str, *, federal_only: bool = False
) -> tuple[list[Source], str]:
    """Return the enabled sources a layer uses for a state, and their fingerprint.

    Args:
        engine: Engine for the reference database, or a connection in a transaction.
        layer: Layer name, such as ``hydro.wetlands``.
        state: Two-letter state code, such as ``TX``.
        federal_only: Whether to leave out the state's own sources.

    Returns:
        The layer's sources for the state, or its federal sources when it has none for the
        state or ``federal_only`` is set, in the order they were added.
    """
    is_federal = Source.state.is_(None)
    query = (
        select(Source, source_signature())
        .where(
            Source.layer == layer,
            Source.is_enabled.is_(True),
            is_federal if federal_only else or_(Source.state == state, is_federal),
        )
        .order_by(Source.id)
    )
    with Session(engine) as session:
        rows = session.execute(query).all()
    selected = [row for row in rows if row[0].state == state] or rows
    return [source for source, _ in selected], ",".join(signature for _, signature in selected)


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
    sources, signature = find_sources_with_signature(
        engine, layer, state, federal_only=federal_only
    )
    if not sources:
        kind = "federal source" if federal_only else "source"
        raise LoadError(f"No enabled {kind} for {layer} in {state}")

    return [
        Load(
            layer=layer,
            source_signature=signature,
            state=state,
            url=planned_source_url(source.download_url, layer, state),
            access_type=source.access_type,
            format=source.format,
            source_layer=None if source.source_layer is None else fill(source.source_layer, state),
            keep={
                field: [fill(value, state) for value in values]
                for field, values in (source.keep or {}).items()
            },
            clip_to_state=source.clip_to_state,
            file_name=None if source.file_name is None else fill(source.file_name, state),
            is_heavy=source.is_heavy,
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
    state outlines. Across requests in this process, loads share the overall and per-host
    limits. Plans with a heavy source also share the heavy limit. A load waiting for a
    slot lets other loads start when they fit. Loads that share a link wait while the first
    one downloads it, then read the same kept file. A link's download is deleted once every load
    using it has finished, unless one of them failed.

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
    uncertain: dict[int, str] = {}
    if run_ids is None:
        run_of = queue_each(engine, plans, errors)
    else:
        run_of = {id(loads): run_id for loads, run_id in zip(plans, run_ids, strict=True)}
    queued = [loads for loads in plans if id(loads) in run_of]
    outlines = [loads for loads in queued if loads[0].layer == STATES_LAYER]
    others = [loads for loads in queued if loads[0].layer != STATES_LAYER]
    planned_runs = [(run_of[id(loads)], loads) for loads in queued]
    try:
        futures = SCHEDULER.register(engine, planned_runs)
    except SQLAlchemyError as registration_error:
        futures = {}
        for run_id, loads in planned_runs:
            future: Future[None] = Future()
            futures[run_id] = future
            run_log = log.bind(layer=loads[0].layer, state=loads[0].state, run_id=run_id)
            try:
                succeeded = reconcile_failed_run(
                    engine, run_id, registration_error, run_log, "load_not_started"
                )
            except LoadOutcomeUnknownError as unknown_error:
                future.set_exception(unknown_error)
            else:
                if succeeded:
                    future.set_result(None)
                else:
                    future.set_exception(registration_error)
    for group in (outlines, others):
        ids = [run_of[id(loads)] for loads in group]
        SCHEDULER.submit(ids)
        for loads, run_id in zip(group, ids, strict=True):
            future = futures[run_id]
            error = future.exception()
            pair = id(loads)
            if isinstance(error, LoadOutcomeUnknownError):
                uncertain[pair] = readable_error(error)
            elif error is not None and not isinstance(error, LoadCanceledError):
                errors[pair] = (
                    f"{loads[0].layer} in {loads[0].state} failed: {readable_error(error)}"
                )

    failed = [f"{loads[0].layer}:{loads[0].state}" for loads in plans if id(loads) in errors]
    unknown = [f"{loads[0].layer}:{loads[0].state}" for loads in plans if id(loads) in uncertain]
    messages = "; ".join(
        errors.get(id(loads), uncertain.get(id(loads), ""))
        for loads in plans
        if id(loads) in errors or id(loads) in uncertain
    )
    if failed:
        raise LoadsFailedError(messages, failed, unknown=unknown)
    if unknown:
        raise LoadOutcomeUnknownError(messages)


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
            log.error("load_not_started", layer=layer, state=state, **failure_details(error))
            errors[id(loads)] = f"{layer} in {state} failed: {readable_error(error)}"
    return run_of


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
        LINKS.finish(loads, downloaded, run_id=run_id, succeeded=succeeded)


def load_hosts(loads: Sequence[Load]) -> list[str]:
    """Return the provider servers a layer and state's loads read from, in name order."""
    return sorted({urlparse(load.url).hostname or "" for load in loads})


def planned_source_url(url: str, layer: str, state: str) -> str:
    try:
        return source_url(fill(url, state))
    except LoadError as error:
        raise LoadError(f"{layer} in {state}: {error}") from error


def source_url(url: str) -> str:
    """Validate a provider URL without changing the source query or path."""
    try:
        parsed = urlparse(url)
        if parsed.scheme in {"http", "https"} and parsed.hostname and parsed.port != 0:
            return url
    except ValueError as error:
        raise LoadError("The provider URL is invalid. Check the source link.") from error
    raise LoadError("The source must have an HTTP or HTTPS URL with a hostname.")


def host_limit(host: str) -> int:
    """Return how many loads run at once against a provider server."""
    return HOST_LOAD_LIMITS.get(host, settings.reference_loads_per_host)


@dataclass
class QueuedLoad:
    """A registered plan waiting for admission."""

    loads: Sequence[Load]
    hosts: Sequence[str]
    work: Callable[[], None]
    future: Future[None]
    is_heavy: bool


class LoadScheduler:
    """Start each load when the total, per-host, and applicable heavy limits have room.

    Loads wait in one queue, in the order they were asked for. Whenever a load is queued
    or one finishes, the queue is read from the front, and each load that fits is started
    on its own thread. A load waiting for a host or heavy slot is skipped so other loads
    can start. Only running loads have a thread, so there are never more
    than ``reference_max_loads`` load threads, however many loads are queued.
    """

    def __init__(self) -> None:
        self._pending: dict[int, QueuedLoad] = {}
        self._queue: list[int] = []
        self._canceling: dict[int, int] = defaultdict(int)
        self._running = 0
        self._running_heavy = 0
        self._running_on: dict[str, int] = defaultdict(int)
        self._lock = threading.Lock()

    def register(
        self, engine: Engine, plans: Sequence[tuple[int, Sequence[Load]]]
    ) -> dict[int, Future[None]]:
        """Reserve links for live plans, including those waiting for outlines."""
        if not plans:
            return {}
        futures: dict[int, Future[None]] = {}
        LINKS.add([loads for _, loads in plans])
        with self._lock:
            for run_id, loads in plans:
                future: Future[None] = Future()
                futures[run_id] = future
                self._pending[run_id] = QueuedLoad(
                    loads,
                    load_hosts(loads),
                    partial(run_plan, engine, loads, run_id),
                    future,
                    any(source.is_heavy for source in loads),
                )
            LOADS_QUEUED.set(len(self._pending))
        # A cancel racing this read either appears in the snapshot or removes the
        # registered entry itself. Neither path can restore a removed entry.
        live: set[int] = set()
        try:
            with engine.connect() as connection:
                live = set(
                    connection.scalars(
                        select(LoadRun.id).where(
                            LoadRun.id.in_(list(futures)),
                            LoadRun.status == "queued",
                        )
                    )
                )
        finally:
            for run_id in futures.keys() - live:
                with self._lock:
                    queued = self._pending.pop(run_id, None)
                    LOADS_QUEUED.set(len(self._pending))
                self._release_queued(run_id, queued)
        return futures

    def submit(self, run_ids: Sequence[int]) -> None:
        """Make registered plans eligible to run after their prerequisites finish."""
        with self._lock:
            self._queue.extend(run_id for run_id in run_ids if run_id in self._pending)
            self._start_what_fits()

    def cancel_queued(self, engine: Engine, run_id: int) -> bool:
        """Commit the queued cancellation before releasing its future and links."""
        with self._lock:
            self._canceling[run_id] += 1
        canceled = False
        queued = None
        try:
            with engine.begin() as connection:
                layer = connection.scalar(
                    update(LoadRun)
                    .where(LoadRun.id == run_id, LoadRun.status == "queued")
                    .values(status="canceled", finished_at=func.now())
                    .returning(LoadRun.layer)
                )
            canceled = layer is not None
            if layer is not None:
                LOADS_FINISHED.labels(status="canceled", layer=layer).inc()
        finally:
            with self._lock:
                if canceled:
                    queued = self._pending.pop(run_id, None)
                    LOADS_QUEUED.set(len(self._pending))
                    if run_id in self._queue:
                        self._queue.remove(run_id)
                self._canceling[run_id] -= 1
                if not self._canceling[run_id]:
                    del self._canceling[run_id]
                    if run_id in self._queue:
                        self._start_what_fits()
            self._release_queued(run_id, queued)
        return canceled

    @staticmethod
    def _release_queued(run_id: int, queued: QueuedLoad | None) -> None:
        if queued is not None:
            try:
                LINKS.finish(queued.loads, [], run_id=run_id, succeeded=True)
            finally:
                queued.future.set_result(None)

    def _fits(self, hosts: Sequence[str]) -> bool:
        """Return whether a load on these servers can start now."""
        return all(self._running_on[host] < host_limit(host) for host in hosts)

    def _start_what_fits(self) -> None:
        """Start every queued load that has room, in queue order. Holds ``_lock``."""
        waiting: list[int] = []
        for run_id in self._queue:
            queued = self._pending[run_id]
            hosts, is_heavy = queued.hosts, queued.is_heavy
            if (
                run_id in self._canceling
                or self._running >= settings.reference_max_loads
                or (is_heavy and self._running_heavy >= settings.reference_max_heavy_loads)
                or not self._fits(hosts)
            ):
                waiting.append(run_id)
                continue
            del self._pending[run_id]
            self._running += 1
            if is_heavy:
                self._running_heavy += 1
            for host in hosts:
                self._running_on[host] += 1
            # A daemon thread, so stopping the API doesn't wait for a load. A load stopped
            # that way is recorded as failed when the API starts again.
            threading.Thread(target=self._run, args=(queued,), daemon=True).start()
        self._queue = waiting
        LOADS_RUNNING.set(self._running)
        LOADS_QUEUED.set(len(self._pending))

    def _run(self, queued: QueuedLoad) -> None:
        """Run one load, then free its room and start whatever now fits."""
        hosts, is_heavy = queued.hosts, queued.is_heavy
        error: BaseException | None = None
        try:
            queued.work()
        except BaseException as caught:
            error = caught
        try:
            with self._lock:
                self._running -= 1
                if is_heavy:
                    self._running_heavy -= 1
                for host in hosts:
                    self._running_on[host] -= 1
                    if not self._running_on[host]:
                        del self._running_on[host]
                self._start_what_fits()
        finally:
            if error is None:
                queued.future.set_result(None)
            else:
                queued.future.set_exception(error)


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
def lock_or_cancel(lock: threading.Lock, ends: float) -> Iterator[None]:
    """Hold a lock, waiting for it in short steps so a canceled load stops waiting.

    Args:
        lock: The lock to hold, such as a download's ``download_lock``.
        ends: The deadline shared with the work protected by the lock.

    Raises:
        LoadCanceledError: The load was canceled while it waited for the lock.
    """
    while True:
        check_load_deadline(ends)
        if lock.acquire(timeout=min(STOP_CHECK_INTERVAL, max(0, ends - time.monotonic()))):
            break
    try:
        check_load_deadline(ends)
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
        self,
        loads: Sequence[Load],
        downloaded: Sequence[tuple[str, str]],
        *,
        run_id: int,
        succeeded: bool,
    ) -> None:
        """Record that a layer and state finished, and delete downloads no load needs.

        Args:
            loads: The layer and state's loads.
            downloaded: The link and download key of each file it downloaded.
            run_id: The load's history ID for cleanup diagnostics.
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
                        try:
                            delete_download(key)
                        except OSError as error:
                            log.error(
                                "download_cleanup_failed", run_id=run_id, **failure_details(error)
                            )
                self._failed.discard(url)
                del self._users[url]


LINKS = LinkUsers()


def is_database_connectivity_error(error: BaseException) -> bool:
    """Identify connection or pool failures rather than errors executing valid SQL."""
    if isinstance(error, TimeoutError):
        return True
    if not isinstance(error, DBAPIError):
        return False
    sqlstate = getattr(error.orig, "sqlstate", "") or ""
    return (
        error.connection_invalidated
        or sqlstate.startswith("08")
        or sqlstate in {"57P01", "57P02", "57P03"}
        or (isinstance(error, OperationalError) and not sqlstate)
    )


def failure_category(error: BaseException) -> str:
    if isinstance(error, LoadCanceledError):
        return "user_cancellation"
    if isinstance(error, LoadError):
        return error.category
    if is_database_connectivity_error(error):
        return "database_connectivity_failure"
    if isinstance(error, SQLAlchemyError):
        return "database_processing_failure"
    if isinstance(error, (zipfile.BadZipFile, json.JSONDecodeError, ZstdError)):
        return "invalid_source_response"
    if isinstance(error, httpx.HTTPError):
        return ProviderRequestError(error).category
    if isinstance(error, httpx.InvalidURL):
        return "invalid_source_definition"
    return "unexpected_application_failure"


def redact_source_links(message: str) -> str:
    """Remove URL paths, user information and query values from diagnostics."""
    return re.sub(r"""https?://[^\s`'"<>]+""", "[source URL]", message, flags=re.IGNORECASE)


def readable_error(error: BaseException) -> str:
    """Return an actionable message without emitting connection details or SQL."""
    if is_database_connectivity_error(error):
        return "The reference database connection failed. Check connectivity and TLS configuration."
    if isinstance(error, DBAPIError) and error.orig is not None:
        # Keep PostgreSQL's primary description, excluding query details and input values.
        diagnostic = getattr(error.orig, "diag", None)
        primary = getattr(diagnostic, "message_primary", None)
        if primary and getattr(error.orig, "sqlstate", None) not in {"P0001"}:
            return (
                "The reference database rejected a processing operation. Check the database logs."
            )
        return redact_source_links((primary or str(error.orig)).split("\n", 1)[0])
    if isinstance(error, httpx.HTTPError):
        return str(ProviderRequestError(error))
    if isinstance(error, httpx.InvalidURL):
        return "The provider URL is invalid. Check the source link."
    if isinstance(error, (zipfile.BadZipFile, json.JSONDecodeError, ZstdError)):
        return "The provider returned malformed data. Check the source link."
    if isinstance(error, (LoadError, LoadCanceledError)):
        return redact_source_links(str(error))
    if isinstance(error, SQLAlchemyError):
        return "The reference database could not process the operation."
    if isinstance(error, OSError) and error.errno is not None and error.errno in errno.errorcode:
        return (
            f"Filesystem operation failed ({errno.errorcode[error.errno]}): "
            f"{os.strerror(error.errno)}."
        )
    return "The loader encountered an unexpected error. Check the API log for the run."


def failure_details(error: BaseException) -> dict[str, Any]:
    """Provide diagnostic context without logging raw exceptions or request URLs."""
    frames = traceback.extract_tb(error.__traceback__)
    details: dict[str, Any] = {
        "error_category": failure_category(error),
        "error": readable_error(error),
        "error_type": type(error).__name__,
    }
    if frames:
        details["error_location"] = f"{Path(frames[-1].filename).name}:{frames[-1].lineno}"
    if isinstance(error, ProviderRequestError):
        details["http_status"] = error.status
        details["cause_type"] = type(error.__cause__).__name__
    if isinstance(error, DBAPIError):
        details["sqlstate"] = getattr(error.orig, "sqlstate", None)
    return details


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
    if cancel_load(run_id):
        return True
    if SCHEDULER.cancel_queued(engine, run_id):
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
        self.progress_unavailable = False

    def record(self, stage_name: str, done: int | None, total: int | None) -> None:
        """Record the stage the load is in and how far along it is.

        Raises:
            LoadCanceledError: The load was canceled.
        """
        ends = deadline()
        check_load_deadline(ends)
        try:
            record_progress(self.engine, [self.run_id], stage_name, done, total)
        except SQLAlchemyError as error:
            if not is_database_connectivity_error(error):
                raise
            if not self.progress_unavailable:
                log.warning(
                    "load_progress_unavailable",
                    run_id=self.run_id,
                    stage=stage_name,
                    error_type=type(error).__name__,
                )
            self.progress_unavailable = True
            check_load_deadline(ends)
        else:
            self.progress_unavailable = False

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
            self.record("downloading", None, None)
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
        self.record("copying", None, None)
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
            deadline.
        LoadOutcomeUnknownError: The run's terminal status could not be verified.
    """
    token = LOAD_DEADLINE.set(time.monotonic() + settings.reference_load_timeout)
    try:
        return run_layer_until_deadline(engine, loads, run_id)
    finally:
        LOAD_DEADLINE.reset(token)


def reconcile_failed_run(
    engine: Engine, run_id: int, error: BaseException, run_log: Any, event: str
) -> bool:
    """Resolve the reported error against the run's persisted terminal status."""
    recording_error = None
    try:
        finish_run(engine, run_id, status="failed", error=readable_error(error))
    except SQLAlchemyError as caught:
        recording_error = caught

    try:
        with engine.connect() as connection:
            status = connection.scalar(select(LoadRun.status).where(LoadRun.id == run_id))
    except SQLAlchemyError as caught:
        outcome_error = failure_details(caught)
        status = None
    else:
        outcome_error = {}

    if status == "succeeded":
        run_log.warning("load_success_confirmed", **failure_details(error))
        return True
    if status not in {"failed", "canceled"}:
        if recording_error is not None:
            outcome_error["recording_error"] = failure_details(recording_error)
        run_log.warning(
            "load_outcome_unknown",
            observed_status=status,
            original_error=failure_details(error),
            **outcome_error,
        )
        raise LoadOutcomeUnknownError(
            f"The outcome of load {run_id} could not be verified. Check its status before retrying."
        ) from error

    run_log.error(event, **failure_details(error))
    if recording_error is not None:
        run_log.error("load_failure_not_recorded", **failure_details(recording_error))
    return False


def run_layer_until_deadline(
    engine: Engine, loads: Sequence[Load], run_id: int
) -> list[tuple[str, str]]:
    """Run ``run_layer``'s steps, with ``LOAD_DEADLINE`` already set for this load."""
    layer, state = loads[0].layer, loads[0].state
    run_log = log.bind(layer=layer, state=state, run_id=run_id, providers=load_hosts(loads))
    # Registered before the load is marked running, so a cancel always finds it.
    cancel = threading.Event()
    with RUNNING_LOADS_LOCK:
        RUNNING_LOADS[run_id] = cancel
    try:
        started = start_run(engine, run_id)
    except SQLAlchemyError as error:
        with RUNNING_LOADS_LOCK:
            RUNNING_LOADS.pop(run_id, None)
        if reconcile_failed_run(engine, run_id, error, run_log, "load_not_started"):
            return []
        raise
    if not started:
        with RUNNING_LOADS_LOCK:
            RUNNING_LOADS.pop(run_id, None)
        run_log.info("load_skipped", reason="canceled while queued")
        return []
    run = LayerRun(engine, run_id)
    run_log.info("load_started", sources=len(loads))
    cancel_token = LOAD_CANCEL.set(cancel)
    success_update_written = False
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
            check_load_deadline(deadline())
            RUNNING_LOADS.pop(run_id, None)
        run.record("swapping", None, None)
        source_version = "; ".join(run.versions) or None
        ends = deadline()
        with engine.begin() as connection:
            rows_loaded = swap(connection, layer, state, run.staged)
            set_database_deadline(connection, ends)
            check_load_deadline(ends)
            try:
                finalize_run(
                    connection,
                    run.run_id,
                    status="succeeded",
                    source_version=source_version,
                    source_signature=loads[0].source_signature,
                    rows_loaded=rows_loaded,
                )
            except DBAPIError as error:
                if getattr(error.orig, "sqlstate", None) in {"55P03", "57014"}:
                    raise LoadDeadlineError(too_long_message()) from error
                raise
            success_update_written = True
            check_load_deadline(ends)
    except LoadCanceledError:
        run_log.info("load_canceled", error_category="user_cancellation")
        try:
            finish_run(engine, run.run_id, status="canceled")
        except SQLAlchemyError as recording_error:
            run_log.error("load_cancel_not_recorded", **failure_details(recording_error))
        raise
    except BaseException as error:
        # Record interrupts as well so they do not leave a running row behind.
        if not reconcile_failed_run(engine, run.run_id, error, run_log, "load_failed"):
            raise
    else:
        run_log.info("load_succeeded", rows_loaded=rows_loaded)
    finally:
        LOAD_CANCEL.reset(cancel_token)
        with RUNNING_LOADS_LOCK:
            RUNNING_LOADS.pop(run_id, None)
        try:
            drop_staged(engine, {name for _, name in run.staged})
        except SQLAlchemyError as recording_error:
            run_log.error("staging_tables_not_dropped", **failure_details(recording_error))
    # Only the worker that wrote the terminal update counts it, once the commit has
    # returned or reconciliation has confirmed that the run is already succeeded.
    if success_update_written:
        LOADS_FINISHED.labels(status="succeeded", layer=layer).inc()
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
        with load_share(load.url) as share:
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
        raise LoadError(str(error), category="invalid_source_response") from error


def check_load_deadline(ends: float) -> None:
    check_canceled()
    if time.monotonic() >= ends:
        raise LoadDeadlineError(too_long_message())


def retry_after(value: str | None) -> float:
    if value is None:
        return 0
    value = value.strip()
    if value.isascii() and value.isdecimal():
        return float(value)
    try:
        date = parsedate_to_datetime(value)
    except ValueError, OverflowError:
        return 0
    if date.tzinfo is None:
        date = date.replace(tzinfo=UTC)
    return max(0, (date - datetime.now(UTC)).total_seconds())


def wait_to_retry(delay: float, ends: float) -> None:
    cancel = LOAD_CANCEL.get()
    remaining = min(delay, max(0, ends - time.monotonic()))
    if cancel is None:
        time.sleep(remaining)
    else:
        cancel.wait(remaining)
    check_load_deadline(ends)


def retry_request[T](
    request: Callable[[float], T], ends: float, *, retry_until: float | None = None
) -> T:
    """Retry a provider read within the time available to this load."""
    for attempt in range(DOWNLOAD_ATTEMPTS):
        request_ends = min(ends, retry_until) if attempt and retry_until is not None else ends
        check_load_deadline(request_ends)
        try:
            result = request(request_ends)
        except httpx.InvalidURL as error:
            raise LoadError("The provider URL is invalid. Check the source link.") from error
        except httpx.HTTPError as error:
            check_load_deadline(request_ends)
            if isinstance(error, httpx.HTTPStatusError):
                status = error.response.status_code
                retryable = status in RETRYABLE_STATUS
                minimum_delay = retry_after(error.response.headers.get("retry-after"))
            else:
                retryable = isinstance(
                    error, (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError)
                )
                # TLS verification failures require a configuration or provider fix.
                cause: BaseException | None = error
                while cause is not None:
                    if isinstance(cause, ssl.SSLCertVerificationError):
                        retryable = False
                        break
                    cause = cause.__cause__
                minimum_delay = 0
            if not retryable or attempt == DOWNLOAD_ATTEMPTS - 1 or minimum_delay > MAX_RETRY_DELAY:
                raise ProviderRequestError(error) from error
            interval = 2**attempt
            delay = max(minimum_delay, random.uniform(interval / 2, interval))  # noqa: S311
            if retry_until is not None and time.monotonic() + delay >= retry_until:
                raise ProviderRequestError(error) from error
            wait_to_retry(delay, ends)
        else:
            check_load_deadline(request_ends)
            return result
    raise AssertionError("A request should succeed or raise on its final attempt")


def request_timeout(ends: float) -> httpx.Timeout:
    return httpx.Timeout(min(DOWNLOAD_TIMEOUT_SECONDS, max(ends - time.monotonic(), 0.001)))


@contextmanager
def load_share(url: str) -> Iterator[Share]:
    """Open the listing with a fresh session on each retry."""
    ends = deadline()
    with ExitStack() as stack:
        stopper = stack.enter_context(DownloadStopper(ends))
        token = LOAD_DEADLINE.set(ends)
        stack.callback(LOAD_DEADLINE.reset, token)

        def connect(ends: float) -> Share:
            with ExitStack() as attempt:
                share = attempt.enter_context(open_share(url, request_timeout(ends), stopper.trace))
                stack.enter_context(attempt.pop_all())
                return share

        yield retry_request(connect, ends)


def valid_zip(path: Path, ends: float) -> bool:
    """Read each member through its CRC check without extracting files."""
    try:
        check_load_deadline(ends)
        with zipfile.ZipFile(path) as archive:
            for member in archive.infolist():
                check_load_deadline(ends)
                with archive.open(member) as contents:
                    while contents.read(UNZIP_CHUNK_SIZE):
                        check_load_deadline(ends)
        check_load_deadline(ends)
    except (
        zipfile.BadZipFile,
        EOFError,
        RuntimeError,
        UnicodeDecodeError,
        ZstdError,
        zlib.error,
        lzma.LZMAError,
    ):
        return False
    except OSError as error:
        if error.errno is not None:
            raise
        # The bzip2 decompressor reports invalid data as OSError without errno.
        return False
    return True


# Accessed under the download's per-link lock. Restarted workers validate old files.
VALIDATED_ZIPS: dict[Path, tuple[int, int, int, int, int]] = {}


def zip_identity(path: Path) -> tuple[int, int, int, int, int]:
    info = path.stat()
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def reusable_download(key: str, kept: Path, expect_zip: bool, ends: float) -> bool:
    if not kept.exists():
        return False
    identity = zip_identity(kept)
    if VALIDATED_ZIPS.get(kept) != identity and (expect_zip or zipfile.is_zipfile(kept)):
        if not valid_zip(kept, ends) or identity != zip_identity(kept):
            delete_download(key)
            return False
        VALIDATED_ZIPS[kept] = identity
    return True


def keep_download(
    kept: Path,
    transfer: Callable[[Path, float], str | None],
    ends: float,
    *,
    expect_zip: bool,
    version_file: Path | None = None,
) -> str | None:
    """Publish a download only after its full body and metadata are written."""
    DOWNLOADS_DIR.mkdir(parents=True, exist_ok=True)
    unfinished = kept.with_suffix(".part")

    def attempt(ends: float) -> str | None:
        try:
            return transfer(unfinished, ends)
        except BaseException:
            unfinished.unlink(missing_ok=True)
            raise

    try:
        result = retry_request(attempt, ends)
        is_zip = expect_zip or zipfile.is_zipfile(unfinished)
        if is_zip and not valid_zip(unfinished, ends):
            raise LoadError(
                "The provider did not return a valid ZIP archive.",
                category="invalid_source_response",
            )
        try:
            if version_file is not None:
                version_file.write_text(result or "")
            check_load_deadline(ends)
            unfinished.replace(kept)
        except BaseException:
            if version_file is not None:
                version_file.unlink(missing_ok=True)
            raise
        if is_zip:
            VALIDATED_ZIPS[kept] = zip_identity(kept)
        return result
    finally:
        unfinished.unlink(missing_ok=True)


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
    ends = deadline()
    with lock_or_cancel(download_lock(key), ends):
        kept = kept_download(key)
        if reusable_download(key, kept, expect_zip=True, ends=ends):
            if on_progress is not None:
                size = kept.stat().st_size
                on_progress(size, size)
            return kept

        def transfer(unfinished: Path, ends: float) -> None:
            with stream_file(share, name, request_timeout(ends)) as response:
                write_download(response, unfinished, on_progress, ends)

        keep_download(kept, transfer, ends, expect_zip=True)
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
        raise LoadError(
            f"Files in format '{load.format}' can't be loaded", category="unsupported_data_format"
        )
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
    ends = deadline()
    with lock_or_cancel(download_lock(url), ends):
        kept = kept_download(url)
        version_file = kept.with_suffix(".version")
        expect_zip = is_zip_link(url)
        if reusable_download(url, kept, expect_zip, ends):
            if on_progress is not None:
                size = kept.stat().st_size
                on_progress(size, size)
            cached_version = version_file.read_text() if version_file.exists() else ""
            return kept, cached_version or None

        def transfer(unfinished: Path, ends: float) -> str | None:
            with (
                DownloadStopper(ends) as stopper,
                httpx.Client(timeout=request_timeout(ends), follow_redirects=True) as client,
                client.stream(
                    "GET",
                    url,
                    headers=FILE_REQUEST_HEADERS,
                    extensions={"trace": stopper.trace},
                ) as response,
            ):
                response.raise_for_status()
                source_version = response.headers.get("last-modified") or response.headers.get(
                    "etag"
                )
                write_download(response, unfinished, on_progress, ends)
            return source_version

        version = keep_download(
            kept, transfer, ends, expect_zip=expect_zip, version_file=version_file
        )
        return kept, version


# The httpx trace steps that hand over a connection's socket: once it opens, and again
# once TLS starts on it.
SOCKET_EVENTS = ("connection.connect_tcp.complete", "connection.start_tls.complete")


class DownloadStopper:
    """Close a download's connection when its load is canceled or expires.

    A provider can take minutes to send even the response headers, and nothing checks for
    a cancel while the download waits for them. Closing the connection ends that wait at
    once, with an error the download turns into ``LoadCanceledError``.

    Used as ``with DownloadStopper(ends) as stopper:`` around the request, with
    ``stopper.trace`` as the request's ``trace`` extension, which hands it each
    connection's socket as it opens. A thread checks the load's cancel every
    ``STOP_CHECK_INTERVAL`` seconds.
    """

    def __init__(self, ends: float) -> None:
        self._cancel = LOAD_CANCEL.get()
        self._ends = ends
        self._sockets: list[socket.socket] = []
        self._lock = threading.Lock()
        self._finished = threading.Event()
        self._watcher = threading.Thread(target=self._watch, daemon=True)

    def __enter__(self) -> DownloadStopper:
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
        if self._stopped():
            self._close()

    def _stopped(self) -> bool:
        return time.monotonic() >= self._ends or (
            self._cancel is not None and self._cancel.is_set()
        )

    def _watch(self) -> None:
        """Close the connections once the load is canceled."""
        while not self._finished.wait(
            min(STOP_CHECK_INTERVAL, max(0, self._ends - time.monotonic()))
        ):
            if self._stopped():
                self._close()
                return

    def _close(self) -> None:
        """Shut each connection down, which ends any read waiting on it."""
        with self._lock:
            for opened in self._sockets:
                with suppress(OSError):
                    opened.shutdown(socket.SHUT_RDWR)


def check_file_response(response: httpx.Response) -> None:
    """Reject responses that cannot describe a complete provider file."""
    if response.status_code == 206 or "content-range" in response.headers:
        raise LoadError(
            "The provider sent a partial file without a range request.",
            category="invalid_source_response",
        )
    media_type = response.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    if media_type in {"text/html", "application/xhtml+xml"}:
        raise LoadError(
            "The provider sent a web page in place of the data file.",
            category="invalid_source_response",
        )


def write_download(
    response: httpx.Response, path: Path, on_progress: Counted | None, ends: float
) -> None:
    """Write a download's body to a file as it arrives.

    Args:
        response: The open download.
        path: File to write to.
        on_progress: Called about once a second with the bytes downloaded and the total,
            and once when the download is complete.
        ends: The deadline shared by the lock and all transfer attempts.
    """
    check_file_response(response)
    length = response.headers.get("content-length")
    total = int(length) if length is not None and length.isdigit() else None
    reported_at = time.monotonic()
    with path.open("wb") as file:
        for chunk in response.iter_raw():
            check_load_deadline(ends)
            file.write(chunk)
            if on_progress is not None and time.monotonic() - reported_at >= PROGRESS_INTERVAL:
                on_progress(response.num_bytes_downloaded, total)
                reported_at = time.monotonic()
    if (
        total is not None
        and response.num_bytes_downloaded != total
        and response.headers.get("content-encoding", "identity") == "identity"
    ):
        raise httpx.RemoteProtocolError("The response ended before the declared Content-Length")
    if on_progress is not None:
        on_progress(response.num_bytes_downloaded, total)


def delete_download(url: str) -> None:
    """Delete a link's kept download, if there is one."""
    kept = kept_download(url)
    kept.unlink(missing_ok=True)
    VALIDATED_ZIPS.pop(kept, None)
    kept.with_suffix(".version").unlink(missing_ok=True)


def is_zip_link(url: str) -> bool:
    return PurePosixPath(urlparse(url).path).suffix.lower() == ".zip"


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
        if is_zip_link(url):
            raise LoadError(
                "The provider did not return a valid ZIP archive.",
                category="invalid_source_response",
            )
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
    ends = deadline()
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
                    check_load_deadline(ends)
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
    options = {name: value for name, value in url.query.items() if isinstance(value, str)}
    connection = "PG:" + make_conninfo(
        host=url.host, port=url.port or 5432, dbname=url.database, user=url.username, **options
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

# Known CPL and libcurl diagnostics, in order of specificity.
GDAL_EXPLANATIONS: list[tuple[tuple[str, ...], str, str]] = [
    (
        (
            "ssl syscall error",
            "server closed the connection unexpectedly",
            "connection to server",
            "unable to establish pg connection",
            "pgconnectdb",
            "ssl connection has been closed",
        ),
        "database_connectivity_failure",
        "GDAL lost or could not open the reference database connection. "
        "Check connectivity and TLS configuration.",
    ),
    (
        ("copy statement failed", "insert feature failed", "pgexec", "pqexec", "sql command"),
        "database_processing_failure",
        "The reference database rejected data during GDAL staging. Check the database logs.",
    ),
    (
        (
            "missing 'features' member",
            "failed to read esrijson",
            "json parsing error",
            "unexpected content type",
            "serviceexception",
        ),
        "invalid_source_response",
        "The provider returned an invalid geospatial response. "
        "Use Check link to inspect the source.",
    ),
    (
        ("reset by server", "connection reset", "empty reply from server"),
        "connection_failure",
        "The provider's server dropped the connection partway through. "
        "This is usually temporary; try the load again later.",
    ),
    (
        ("connection timed out",),
        "provider_timeout",
        "The provider's server didn't answer. The site may be down; try the load again later.",
    ),
    (
        ("operation timed out", "operation too slow"),
        "provider_timeout",
        "The provider stopped responding before its request completed. Try again later.",
    ),
    (
        ("failed to connect", "could not connect", "couldn't connect"),
        "connection_failure",
        "The provider's server didn't answer. The site may be down; try the load again later.",
    ),
    (
        ("could not resolve host", "couldn't resolve host"),
        "connection_failure",
        "The provider's server couldn't be found. Check the link, or try again later.",
    ),
    (
        ("not recognized as being in a supported file format", "unable to open datasource"),
        "invalid_source_response",
        "The link didn't give data that can be read. Open it with Check link to see what "
        "it returns.",
    ),
]
GDAL_HTTP_STATUS = re.compile(r"HTTP(?: response| error)? code\s*:\s*(\d{3})", re.IGNORECASE)
GDAL_MISSING_LAYER = re.compile(
    r"couldn.t fetch requested layer|layer .* not found|no such layer", re.IGNORECASE
)
GDAL_MISSING_FIELD = re.compile(r"field .* not found", re.IGNORECASE)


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
    ends = deadline()
    check_load_deadline(ends)
    seconds_left = ends - time.monotonic()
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
                printed = read_progress(process.stdout, on_progress, ends)
            exit_code = process.wait()
        if on_progress is None:
            output.seek(0)
            printed = output.read().decode(errors="replace")
        errors.seek(0)
        error_text = errors.read().decode(errors="replace")
    stopper.raise_if_stopped()
    check_load_deadline(ends)
    errors_found = gdal_error_lines(error_text)
    if exit_code != 0 or errors_found:
        raise gdal_failure(errors_found)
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
            raise LoadDeadlineError(too_long_message())


def gdal_error_lines(stderr: str) -> list[str]:
    return [
        line.split(":", 1)[1].strip().split(" with the following drivers", 1)[0]
        for line in stderr.splitlines()
        if line.startswith("ERROR")
        and ":" in line
        and not any(noise in line for noise in GDAL_NOISE)
    ]


def gdal_failure(errors: list[str]) -> LoadError:
    message = " ".join(errors)
    if status := GDAL_HTTP_STATUS.search(message):
        code = int(status[1])
        category, explanation = provider_status(code)
        return LoadError(f"{explanation} (HTTP {code}).", category=category)
    if GDAL_MISSING_LAYER.search(message):
        return LoadError(
            "The configured source layer was not found. Use Check link to list available layers.",
            category="missing_source_layer",
        )
    if GDAL_MISSING_FIELD.search(message):
        return LoadError(redact_source_links(message), category="missing_source_field")
    for causes, category, explanation in GDAL_EXPLANATIONS:
        if any(cause in message.lower() for cause in causes):
            return LoadError(explanation, category=category)
    return LoadError(
        "GDAL could not process the dataset. Check the source link, layer and format.",
        category="unexpected_application_failure",
    )


def explain_gdal_error(stderr: str) -> str:
    """Turn GDAL's diagnostics into a message for the administration interface."""
    return str(gdal_failure(gdal_error_lines(stderr)))


def read_progress(output: IO[bytes], on_progress: Counted, ends: float) -> str:
    """Read a GDAL tool's ``-progress`` output as it prints, reporting each percent.

    The tool prints ``0...10...20...`` up to ``100 - done.``, one number at a time.

    Args:
        output: The tool's standard output.
        on_progress: Called with each percent and a total of 100.
        ends: The deadline shared with the GDAL subprocess.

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
            check_load_deadline(ends)
            on_progress(min(int(number), 100), 100)
            number = ""
    if number:
        check_load_deadline(ends)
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


def add_columns(
    connection: Connection, table: Table, staged: Sequence[Table], ends: float
) -> Table:
    """Add each staged field the layer table doesn't have yet, as a column of the same type.

    Args:
        connection: Connection with an open transaction on the reference database.
        table: The layer table.
        staged: The staged tables being swapped in.
        ends: The deadline shared with the enclosing swap.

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
            set_database_deadline(connection, ends)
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
            f"The provider may have renamed them; the layer was not touched.",
            category="missing_source_field",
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


def set_database_deadline(connection: Connection, ends: float) -> None:
    """Apply the remaining load budget to PostgreSQL waits and statement execution."""
    check_load_deadline(ends)
    remaining_ms = max(1, min(math.floor((ends - time.monotonic()) * 1000), 2_147_483_647))
    timeout = f"{remaining_ms}ms"
    connection.execute(
        select(
            func.set_config("lock_timeout", timeout, True),
            func.set_config("statement_timeout", timeout, True),
        )
    )


def swap(connection: Connection, layer: str, state: str, staged: Sequence[tuple[Load, str]]) -> int:
    """Replace the state's rows in a layer with its staged sources, in one transaction.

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
    ends = deadline()
    check_load_deadline(ends)
    lock_timeout, statement_timeout = connection.execute(
        select(func.current_setting("lock_timeout"), func.current_setting("statement_timeout"))
    ).one()
    try:
        set_database_deadline(connection, ends)
        connection.execute(select(func.pg_advisory_xact_lock(func.hashtext(layer))))
        check_load_deadline(ends)
        staged_tables = [
            Table(name, MetaData(), schema=STAGING_SCHEMA, autoload_with=connection)
            for _, name in staged
        ]
        if any(load.clip_to_state for load, _ in staged) and not has_outline(connection, state):
            raise LoadError(
                f"{layer} is cut at the state line. "
                f"Load {STATES.schema}.{STATES.name} for {state} first."
            )
        set_database_deadline(connection, ends)
        table = layer_table(connection, layer)
        set_database_deadline(connection, ends)
        table = add_columns(connection, table, staged_tables, ends)

        set_database_deadline(connection, ends)
        in_state = table.c.state == state
        connection.execute(delete(table).where(in_state))
        for (load, _), staged_table in zip(staged, staged_tables, strict=True):
            columns, rows = staged_rows(load, staged_table, table)
            set_database_deadline(connection, ends)
            connection.execute(insert(table).from_select(columns, rows))

        set_database_deadline(connection, ends)
        rows_loaded = connection.scalar(select(func.count()).select_from(table).where(in_state))
        if layer == STATES_LAYER:
            set_database_deadline(connection, ends)
            unusable = connection.scalar(
                select(
                    select(literal(1))
                    .select_from(table)
                    .where(
                        in_state,
                        or_(
                            table.c.geom.is_(None),
                            func.ST_IsEmpty(table.c.geom),
                            func.ST_Dimension(table.c.geom) != 2,
                            ~func.ST_IsValid(table.c.geom),
                        ),
                    )
                    .exists()
                )
            )
            if not rows_loaded or unusable:
                raise LoadError(
                    f"The replacement outline for {state} has no usable state boundary.",
                    category="invalid_state_outline",
                )

        view_schema, view_name = state_view_name(layer, state).split(".")
        view = Table(view_name, MetaData(), schema=view_schema)
        set_database_deadline(connection, ends)
        connection.execute(DropView(view, if_exists=True))
        set_database_deadline(connection, ends)
        connection.execute(CreateView(select(table).where(in_state), view_name, schema=view_schema))
    except DBAPIError as error:
        if getattr(error.orig, "sqlstate", None) in {"55P03", "57014"}:
            raise LoadDeadlineError(too_long_message()) from error
        raise
    connection.execute(
        select(
            func.set_config("lock_timeout", lock_timeout, True),
            func.set_config("statement_timeout", statement_timeout, True),
        )
    )
    check_load_deadline(ends)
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
    if not staged_names:
        return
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
        layers = connection.scalars(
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
            .returning(LoadRun.layer)
        ).all()
    for layer in layers:
        LOADS_FINISHED.labels(status="failed", layer=layer).inc()
    if layers:
        log.warning("interrupted_loads_failed", count=len(layers))
    return len(layers)


def finish_run(
    engine: Engine,
    run_id: int,
    *,
    status: str,
    error: str | None = None,
) -> None:
    """Record a failed or canceled load once its work has stopped."""
    with engine.begin() as connection:
        layer = finalize_run(connection, run_id, status=status, error=error)
    if layer is not None:
        LOADS_FINISHED.labels(status=status, layer=layer).inc()


def finalize_run(
    connection: Connection,
    run_id: int,
    *,
    status: str,
    source_version: str | None = None,
    source_signature: str | None = None,
    rows_loaded: int | None = None,
    error: str | None = None,
) -> str | None:
    """Record the outcome inside the caller's transaction and return the updated layer."""
    layer = connection.scalar(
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
            source_signature=source_signature,
            rows_loaded=rows_loaded,
            error=error,
            finished_at=func.clock_timestamp(),
        )
        .returning(LoadRun.layer)
    )
    if status == "succeeded" and layer is None:
        raise LoadError("The load run changed before the replacement data could be committed.")
    return layer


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

    filled_url = source_url(fill(url, state))
    ends = deadline()
    with ExitStack() as stack:
        stack.enter_context(LOAD_DEADLINE.set(ends))
        check_load_deadline(ends)
        settings.reference_work_dir.mkdir(parents=True, exist_ok=True)
        work_dir = stack.enter_context(
            tempfile.TemporaryDirectory(prefix="reference-check-", dir=settings.reference_work_dir)
        )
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
        osm = []
        if format_ == "OSM" or (
            access_type == "file"
            and urlparse(filled_url).path.lower().endswith((".osm", ".osm.pbf"))
        ):
            osm = ["-oo", f"CONFIG_FILE={OSM_CONFIG}"]
        output = run_gdal("ogrinfo", ["-json", "-so", "-al", *osm, dataset])
        try:
            info: dict[str, Any] = json.loads(output)
            layers = [
                SourceLayer(
                    name=item["name"], fields=[field["name"] for field in item.get("fields", [])]
                )
                for item in info["layers"]
            ]
            driver = info["driverShortName"]
        except (ValueError, TypeError, KeyError, AttributeError) as error:
            raise LoadError(
                "GDAL could not read the provider's layer and field metadata.",
                category="invalid_source_response",
            ) from error

    check_load_deadline(ends)
    return CheckedLink(format=driver, layers=layers)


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
        with load_share(url) as share:
            name, _ = matching_files(share, file_name)[0]
            downloaded = download_share_file(
                share, share_key(url, name), name, for_stage(progress, "downloading")
            )
    except ShareError as error:
        raise LoadError(str(error), category="invalid_source_response") from error
    folder = work_dir / "share"
    unzip(downloaded, folder, for_stage(progress, "unzipping"))
    return folder


def current_version(url: str, retry_until: float) -> tuple[str | None, str | None, datetime]:
    """Ask a link for its current version without downloading the file.

    Only the response headers are read; the file itself is not downloaded.

    Args:
        url: Download link.
        retry_until: Monotonic end of the scan-wide retry window.

    Returns:
        The version header, any error, and when the response or failure was observed.
    """

    def request(ends: float) -> tuple[str | None, datetime]:
        with (
            DownloadStopper(ends) as stopper,
            httpx.Client(follow_redirects=True, timeout=request_timeout(ends)) as client,
            client.stream(
                "GET", url, headers=FILE_REQUEST_HEADERS, extensions={"trace": stopper.trace}
            ) as response,
        ):
            response.raise_for_status()
            check_file_response(response)
            version = response.headers.get("last-modified") or response.headers.get("etag")
            return version, datetime.now(UTC)

    try:
        ends = min(deadline(), time.monotonic() + DOWNLOAD_TIMEOUT_SECONDS)
        version, observed_at = retry_request(request, ends, retry_until=retry_until)
        return version, None, observed_at
    except LoadDeadlineError:
        return None, "The provider version check timed out.", datetime.now(UTC)
    except (LoadError, httpx.InvalidURL) as error:
        return None, readable_error(error), datetime.now(UTC)


def source_check(
    layer: str,
    state: str,
    sources: Sequence[Source],
    versions: dict[str, tuple[str | None, str | None, datetime]],
    retry_until: float,
) -> dict[str, Any]:
    """Ask one layer and state's file sources for their versions, as a ``source_checks`` row.

    Args:
        layer: Layer name, such as ``hydro.wetlands``.
        state: Two-letter state code, such as ``TX``.
        sources: The sources the layer would load from now.
        versions: Each link's answer so far, so a link is asked once. Filled in here.
        retry_until: Monotonic end of the scan-wide retry window.

    Returns:
        The row to insert into ``public.source_checks``.
    """
    current: list[str] = []
    errors: list[str] = []
    observed: list[datetime] = []
    for source in sources:
        # Like the load's own version list: nothing for a share, an empty entry for a service.
        if source.access_type == "share":
            continue
        if source.access_type != "file":
            current.append("")
            continue
        url = fill(source.download_url, state)
        if url not in versions:
            versions[url] = current_version(url, retry_until)
        version, error, checked_at = versions[url]
        observed.append(checked_at)
        current.append(version or "")
        if error is not None:
            errors.append(error)
    version_text = "; ".join(current) or None
    return {
        "layer": layer,
        "state": state,
        "source_version": version_text,
        "checked_at": min(observed),
        "error": "; ".join(errors) or None,
    }


def latest_successful_loads() -> Select[str, str, str | None, datetime, str | None, bool]:
    """Return one installed version and completion timestamp per layer and state."""
    completed_at = func.coalesce(LoadRun.finished_at, LoadRun.started_at)
    return (
        select(
            LoadRun.layer,
            LoadRun.state,
            LoadRun.source_version,
            completed_at.label("completed_at"),
            LoadRun.source_signature.label("loaded_signature"),
            LoadRun.federal_only,
        )
        .where(LoadRun.status == "succeeded")
        .ext(distinct_on(LoadRun.layer, LoadRun.state))
        .order_by(
            LoadRun.layer,
            LoadRun.state,
            completed_at.desc(),
            LoadRun.id.desc(),
        )
    )


def check_sources(engine: Engine, *, progress: SourcesProgress | None = None) -> int:
    """Ask each loaded layer's sources whether their files changed since the last load.

    Every layer and state with a successful load is checked against the sources it would
    load from now: only the federal ones when its last load was federal-only. A link is
    asked once, even when several layers or states share it. Each answer is recorded in
    ``public.source_checks``. Web services and shares have no file version, so a layer
    with no file source is not checked.

    Args:
        engine: Engine for the reference database.
        progress: Called before each layer and state is checked, with how many are
            checked so far, how many there are, and the layer and state.

    Returns:
        How many layers and states were checked.
    """
    query = latest_successful_loads()
    with Session(engine) as session:
        loaded = {(row.layer, row.state): row for row in session.execute(query)}

    to_check: list[tuple[str, str, list[Source], str]] = []
    for (layer, state), run in loaded.items():
        sources, signature = find_sources_with_signature(
            engine, layer, state, federal_only=run.federal_only
        )
        if any(source.access_type == "file" for source in sources):
            to_check.append((layer, state, sources, signature))

    versions: dict[str, tuple[str | None, str | None, datetime]] = {}
    checks: list[dict[str, Any]] = []
    # Once the scan's retry window expires, later URLs still get one attempt.
    retry_until = time.monotonic() + DOWNLOAD_TIMEOUT_SECONDS
    for checked, (layer, state, sources, signature) in enumerate(to_check):
        if progress is not None:
            progress(checked, len(to_check), layer, state)
        check = source_check(layer, state, sources, versions, retry_until)
        check["source_signature"] = signature
        checks.append(check)

    if checks:
        with engine.begin() as connection:
            installed_query = query.subquery()
            latest = {
                (row.layer, row.state): row
                for row in connection.execute(
                    select(
                        installed_query,
                        current_source_signature(
                            installed_query.c.layer,
                            installed_query.c.state,
                            installed_query.c.federal_only,
                        ).label("current_signature"),
                    )
                )
            }
            for check in checks:
                pair = check["layer"], check["state"]
                installed = latest.get(pair)
                signature = check["source_signature"]
                check["installed_version"] = None
                check["update_available"] = False
                if installed is None or signature != installed.current_signature:
                    continue
                if (
                    installed.loaded_signature is not None
                    and installed.loaded_signature != signature
                ):
                    check["update_available"] = check["error"] is None
                    continue
                comparable = check["checked_at"] >= installed.completed_at or (
                    installed.source_version is not None
                    and installed.source_version == loaded[pair].source_version
                    and installed.loaded_signature == loaded[pair].loaded_signature
                )
                if comparable:
                    check["installed_version"] = installed.source_version
                    check["update_available"] = (
                        check["error"] is None
                        and check["source_version"] != installed.source_version
                    )
            connection.execute(insert(SourceCheck), checks)
    log.info(
        "sources_checked",
        checked=len(checks),
        updates=sum(check["update_available"] for check in checks),
        errors=sum(check["error"] is not None for check in checks),
    )
    return len(checks)
