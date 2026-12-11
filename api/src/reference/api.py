"""Reference database endpoints, used by the admin page.

- ``/states``: every state's code and full name, for the **Add a state** box.
- ``/layers``: every layer, one column each in the **Load** table.
- ``/loads``: load a list of layer and state pairs, the admin page's **Load** button, and
  read the last load of each layer and state.
- ``/loads/{run_id}/cancel``: cancel a running load, the **Cancel** button.
- ``/sources``: list, add, and edit sources.
- ``/sources/check``: open a link and list its layers and fields, before saving. The
  answer streams back as the link downloads and unzips, so the page can show how far
  along it is.
- ``/sources/checks``: check every loaded layer's source for a newer file, the **Check for
  updates** button and the weekly scheduled job, and read what the last check found. The
  check streams back each source as it's checked, so the page can show how far along it is.
"""

import queue
import threading
from collections.abc import Callable, Iterator, Sequence
from compression.zstd import ZstdError
from datetime import datetime
from secrets import compare_digest
from typing import Annotated, Any, Literal

import httpx
import structlog
from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Engine, and_, false, func, select
from sqlalchemy.dialects.postgresql import distinct_on
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from src.core.config import settings
from src.core.database import reference_engine
from src.reference.load import (
    CheckedLink,
    Load,
    LoadAlreadyActiveError,
    LoadError,
    LoadOutcomeUnknownError,
    LoadsFailedError,
    cancel_run,
    check_link,
    check_sources,
    current_source_signature,
    failure_details,
    is_layer_name,
    latest_successful_loads,
    plan_loads,
    queue_runs,
    readable_error,
    run_loads,
)
from src.reference.models.public import LoadRun, Source, SourceCheck
from src.reference.state_codes import STATE_FIPS, STATE_NAMES

log = structlog.get_logger(__name__)

router = APIRouter(prefix="/reference", tags=["reference"])

STATE_PATTERN = r"^[A-Z]{2}$"
URL_PATTERN = r"^https?://"
ACCESS_TYPE_PATTERN = r"^(file|service|share)$"


class LoadRequest(BaseModel):
    """One layer and state to load, one checked box on the admin page.

    Attributes:
        layer: Layer name, such as ``boundaries.places``.
        state: Two-letter state code, such as ``TX``.
        federal_only: Whether to load only from the layer's federal sources, even when the
            state has its own. The page's **All states (Federal only)** row sets it.
    """

    layer: str
    state: str = Field(pattern=STATE_PATTERN)
    federal_only: bool = False


class StateRead(BaseModel):
    """A state, searchable by code or full name.

    Attributes:
        code: Two-letter state code, such as ``NC``.
        name: Full name, such as ``North Carolina``.
    """

    code: str
    name: str


class LayerRead(BaseModel):
    """A layer, with the names the admin page shows.

    Attributes:
        name: Layer name, such as ``hydro.wetlands``. The page sends this to load it.
        title: The layer's table, such as ``wetlands``.
        group: The layer's schema, such as ``hydro``.
        has_federal_source: Whether the layer has an enabled federal source, so it can be
            loaded for all states.
    """

    name: str
    title: str
    group: str
    has_federal_source: bool


class LoadRead(BaseModel):
    """The last load of one layer and state.

    Attributes:
        id: The load's run id, for canceling it.
        layer: Layer name, such as ``hydro.wetlands``.
        state: Two-letter state code, such as ``TX``.
        federal_only: Whether the load left out the state's own sources.
        status: ``queued``, ``running``, ``succeeded``, ``failed``, or ``canceled``.
        stage: While running: ``downloading``, ``unzipping``, ``copying``, or ``swapping``.
        progress_done: How far along the stage is: bytes while downloading or unzipping,
            percent while copying.
        progress_total: The stage's total, in the same units. Empty while downloading
            when the source doesn't say the file's size, and while swapping.
        rows_loaded: Rows in the layer for the state after the load, once it succeeded.
        source_version: The source's version or last-updated date, once it succeeded.
        error: Why the load failed.
        started_at: When the load started, or when it was asked for while it's queued.
        finished_at: When the load ended, or ``None`` while it's running.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    layer: str
    state: str
    federal_only: bool
    status: str
    stage: str | None
    progress_done: int | None
    progress_total: int | None
    rows_loaded: int | None
    source_version: str | None
    error: str | None
    started_at: datetime
    finished_at: datetime | None


class LoadsStarted(BaseModel):
    """Response when loads have been started.

    Attributes:
        loads: The layer and state pairs being loaded.
    """

    loads: list[LoadRequest]


class SourceCreate(BaseModel):
    """A new source, usually a state source from the **Add source** form.

    Attributes:
        layer: Layer name, such as ``hydro.wetlands``.
        state: Two-letter state code, or ``None`` for a federal source.
        download_url: Link, which may hold ``{state}`` and ``{fips}``.
        access_type: ``file``, ``service``, or ``share``.
        format: GDAL format name, such as ``GPKG``.
        source_layer: Layer name inside the dataset, or ``None`` for its only layer.
        file_name: For a share, the files to load, such as ``pipeline{county}.zip``.
        keep: Provider field to the values to keep, or ``None`` to keep every row.
        clip_to_state: Whether to cut the data at the state line.
        license: Source license.
        attribution: Required attribution text.
        is_enabled: Whether loads use this source.
        is_heavy: Whether loads using this source count toward the heavy load limit.
    """

    layer: str
    state: str | None = Field(default=None, pattern=STATE_PATTERN)
    download_url: str = Field(pattern=URL_PATTERN)
    access_type: str = Field(pattern=ACCESS_TYPE_PATTERN)
    format: str = Field(min_length=1)
    source_layer: str | None = None
    file_name: str | None = None
    keep: dict[str, list[str]] | None = None
    clip_to_state: bool = False
    license: str | None = None
    attribution: str | None = None
    is_enabled: bool = True
    is_heavy: bool = False


class SourceUpdate(BaseModel):
    """Changes to a source from the **Edit source** form. Only the fields sent change.

    Attributes:
        download_url: Link, which may hold ``{state}`` and ``{fips}``.
        access_type: ``file``, ``service``, or ``share``.
        format: GDAL format name, such as ``GPKG``.
        source_layer: Layer name inside the dataset, or ``None`` for its only layer.
        file_name: For a share, the files to load, such as ``pipeline{county}.zip``.
        keep: Provider field to the values to keep, or ``None`` to keep every row.
        clip_to_state: Whether to cut the data at the state line.
        license: Source license.
        attribution: Required attribution text.
        is_enabled: Whether loads use this source.
        is_heavy: Whether loads using this source count toward the heavy load limit.
    """

    download_url: str | None = Field(default=None, pattern=URL_PATTERN)
    access_type: str | None = Field(default=None, pattern=ACCESS_TYPE_PATTERN)
    format: str | None = Field(default=None, min_length=1)
    source_layer: str | None = None
    file_name: str | None = None
    keep: dict[str, list[str]] | None = None
    clip_to_state: bool | None = None
    license: str | None = None
    attribution: str | None = None
    is_enabled: bool | None = None
    is_heavy: bool = False


class SourceRead(BaseModel):
    """A ``public.sources`` row.

    Attributes:
        id: Row id.
        layer: Layer name, such as ``hydro.wetlands``.
        state: Two-letter state code, or ``None`` for a federal source.
        download_url: Link, which may hold ``{state}`` and ``{fips}``.
        access_type: ``file``, ``service``, or ``share``.
        format: GDAL format name.
        source_layer: Layer name inside the dataset.
        file_name: For a share, the files to load, such as ``pipeline{county}.zip``.
        keep: Provider field to the values to keep.
        clip_to_state: Whether the data is cut at the state line.
        license: Source license.
        attribution: Required attribution text.
        is_enabled: Whether loads use this source.
        is_heavy: Whether loads using this source count toward the heavy load limit.
        updated_at: When the row was last changed.
    """

    model_config = ConfigDict(from_attributes=True)

    id: int
    layer: str
    state: str | None
    download_url: str
    access_type: str
    format: str
    source_layer: str | None
    file_name: str | None
    keep: dict[str, list[str]] | None
    clip_to_state: bool
    license: str | None
    attribution: str | None
    is_enabled: bool
    is_heavy: bool
    updated_at: datetime


class CheckRequest(BaseModel):
    """A link to open before saving it, from the **Check link** button.

    Attributes:
        layer: Layer name, such as ``boundaries.places``.
        state: Two-letter state code used to fill ``{state}`` and ``{fips}``.
        download_url: Link, which may hold ``{state}`` and ``{fips}``.
        access_type: ``file``, ``service``, or ``share``.
        format: GDAL format name, such as ``ESRIJSON``. Services need it to be read.
        file_name: For a share, the files to load, such as ``pipeline{county}.zip``.
    """

    layer: str
    state: str = Field(pattern=STATE_PATTERN)
    download_url: str = Field(pattern=URL_PATTERN)
    access_type: str = Field(default="file", pattern=ACCESS_TYPE_PATTERN)
    format: str = ""
    file_name: str | None = None


class CheckedLayer(BaseModel):
    """One layer found in the link.

    Attributes:
        name: The layer's name.
        fields: The layer's field names.
    """

    name: str
    fields: list[str]


class CheckResult(BaseModel):
    """What the link holds.

    Attributes:
        format: GDAL format name, such as ``GPKG``.
        layers: Every layer in the link, with its fields. A load keeps every field.
    """

    format: str
    layers: list[CheckedLayer]


class CheckEvent(BaseModel):
    """One line of a link check's streamed answer.

    The lines come in order: ``downloading`` (repeated as the file arrives) and
    ``unzipping`` (repeated as a zip is unzipped) for a file link, ``reading`` while the
    fields are read, then ``done`` with the result or ``failed`` with the reason.

    Attributes:
        stage: ``downloading``, ``unzipping``, ``reading``, ``done``, or ``failed``.
        progress_done: Bytes downloaded or unzipped so far.
        progress_total: The total bytes to download or unzip. Empty while downloading
            when the source doesn't say the file's size.
        result: What the link holds, when done.
        error: Why the link couldn't be checked, when failed.
    """

    stage: Literal["downloading", "unzipping", "reading", "done", "failed"]
    progress_done: int | None = None
    progress_total: int | None = None
    result: CheckResult | None = None
    error: str | None = None


class SourcesCheckEvent(BaseModel):
    """One line of a change check's streamed answer.

    The lines come in order: ``checking`` before each loaded layer and state is checked,
    then ``done`` with how many were checked, or ``failed`` with the reason.

    Attributes:
        stage: ``checking``, ``done``, or ``failed``.
        checked: How many layers and states are checked so far.
        total: How many layers and states there are to check.
        layer: The layer being checked, while checking.
        state: The state being checked, while checking.
        error: Why the check couldn't finish, when failed.
    """

    stage: Literal["checking", "done", "failed"]
    checked: int | None = None
    total: int | None = None
    layer: str | None = None
    state: str | None = None
    error: str | None = None


class SourceUpdateRead(BaseModel):
    """A loaded layer whose last change check found a newer file or an error.

    Attributes:
        layer: Layer name, such as ``hydro.wetlands``.
        state: Two-letter state code, such as ``TX``.
        last_pulled: When the layer last loaded successfully for the state.
        federal_only: Whether that load left out the state's own sources, and so did the
            check. Loading the pair again the same way needs ``federal_only`` too.
        error: Why the source couldn't be checked, or ``None`` when it has a newer file.
    """

    layer: str
    state: str
    last_pulled: datetime | None
    federal_only: bool
    error: str | None


class SourceChecksRead(BaseModel):
    """What the last change check found.

    Attributes:
        checked_at: When the last check ran, or ``None`` before the first one. Layers may
            have been loaded again since.
        checked_count: How many loaded layers and states have a check that still applies.
        unchecked_count: How many don't: never checked, changed since the check, or with no
            file to check, such as a service or share.
        updates: The loaded layers with a newer file or an error, by layer and state.
    """

    checked_at: datetime | None
    checked_count: int
    unchecked_count: int
    updates: list[SourceUpdateRead]


def get_reference_engine() -> Engine:
    """FastAPI dependency: the reference database engine. Tests override it."""
    return reference_engine


ReferenceEngine = Annotated[Engine, Depends(get_reference_engine)]


def run_background_loads(
    engine: Engine, plans: Sequence[Sequence[Load]], run_ids: Sequence[int]
) -> None:
    """Run the requested loads in the background.

    Each load records its outcome in ``public.load_runs`` and logs any failure, so a
    failure is not raised again here.

    Args:
        engine: Engine for the reference database.
        plans: The loads for each layer and state.
        run_ids: Each layer and state's queued run, in the order of ``plans``.
    """
    try:
        run_loads(engine, plans, run_ids)
    except LoadsFailedError as error:
        log.warning("background_load_failed", failed=error.failed, total=len(plans))
        if error.unknown:
            log.warning("background_load_outcome_unknown", unknown=error.unknown, total=len(plans))
    except LoadOutcomeUnknownError as error:
        log.warning("background_load_outcome_unknown", total=len(plans), **failure_details(error))
    except (LoadError, httpx.HTTPError, OSError, SQLAlchemyError) as error:
        log.error("background_load_failed", total=len(plans), **failure_details(error))


def check_layer_and_state(layer: str, state: str | None) -> None:
    """Raise 422 when the layer or the state code is unknown.

    Args:
        layer: Layer name, such as ``hydro.wetlands``.
        state: Two-letter state code, or ``None``.

    Raises:
        HTTPException: 422 for an unknown layer or state code.
    """
    if not is_layer_name(layer):
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"No layer named '{layer}'")
    if state is not None and state not in STATE_FIPS:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, f"Unknown state code '{state}'")


@router.get("/states")
def list_states() -> list[StateRead]:
    """List every state's code and full name, by name.

    Returns:
        The 50 states and the District of Columbia.
    """
    states = [StateRead(code=code, name=name) for code, name in STATE_NAMES.items()]
    return sorted(states, key=lambda state: state.name)


@router.get("/layers")
def list_layers(engine: ReferenceEngine) -> list[LayerRead]:
    """List every layer that has a source, by name.

    Args:
        engine: Engine for the reference database.

    Returns:
        Each layer, with its table name as the title, its schema as the group, and whether
        it has an enabled federal source.
    """
    query = (
        select(
            Source.layer,
            func.bool_or(and_(Source.state.is_(None), Source.is_enabled.is_(True))),
        )
        .group_by(Source.layer)
        .order_by(Source.layer)
    )
    with Session(engine) as session:
        found = session.execute(query).all()
    layers = []
    for name, has_federal_source in found:
        schema, table_name = name.split(".")
        layers.append(
            LayerRead(
                name=name,
                title=table_name,
                group=schema,
                has_federal_source=has_federal_source,
            )
        )
    return layers


# Shown for a check whose answer may not fit a load that finished after it.
PREDATES_LOAD = "This check predates the latest load. Check for updates again."


@router.get("/loads")
def list_loads(engine: ReferenceEngine) -> list[LoadRead]:
    """List the last load of each layer and state, federal-only and not.

    The admin page asks for this every few seconds while a load is running.

    Args:
        engine: Engine for the reference database.

    Returns:
        The newest ``public.load_runs`` row for each layer and state, and for each
        ``federal_only`` value it was loaded with, so a later load from a state's own source
        doesn't hide how the federal-only one ended.
    """
    query = (
        select(LoadRun)
        .ext(distinct_on(LoadRun.layer, LoadRun.state, LoadRun.federal_only))
        .order_by(
            LoadRun.layer,
            LoadRun.state,
            LoadRun.federal_only,
            LoadRun.started_at.desc(),
            LoadRun.id.desc(),
        )
    )
    with Session(engine) as session:
        return [LoadRead.model_validate(run) for run in session.scalars(query)]


@router.post("/loads", status_code=status.HTTP_202_ACCEPTED)
def start_loads(
    body: Annotated[list[LoadRequest], Body(min_length=1)],
    background_tasks: BackgroundTasks,
    engine: ReferenceEngine,
) -> LoadsStarted:
    """Load a list of layer and state pairs. Returns right away; loads run in the background.

    Pairs that share a link, such as several states from one national file, are loaded
    from a single download. Each pair is recorded in ``public.load_runs`` as ``queued``
    before this answers, one row per layer and state, and the row then records how the
    load went.

    A pair uses the state's own sources, or the layer's federal sources when the state has
    none. A pair with ``federal_only`` set uses only the federal sources. Either way the
    load replaces all of the state's rows in the layer.

    Args:
        body: The layer and state pairs to load. Repeated pairs are loaded once.
        background_tasks: FastAPI's background task list.
        engine: Engine for the reference database.

    Returns:
        The layer and state pairs being loaded.

    Raises:
        HTTPException: 422 listing every pair that can't be loaded, including a pair that
            already has a queued or running load, or is asked for both with and without
            ``federal_only``. Nothing is started when any pair has a problem.
    """
    pairs = {(item.layer, item.state): item.federal_only for item in body}
    asked = dict.fromkeys((item.layer, item.state, item.federal_only) for item in body)
    problems = [
        f"{layer} in {state} is asked for both with and without federal_only"
        for layer, state in pairs
        if (layer, state, True) in asked and (layer, state, False) in asked
    ]
    plans: list[list[Load]] = []

    # One snapshot of the sources for every pair, so a source edited meanwhile can't give some
    # states the old link and others the new one.
    with (
        engine.connect().execution_options(isolation_level="REPEATABLE READ") as connection,
        connection.begin(),
    ):
        for (layer, state), federal_only in pairs.items():
            try:
                plans.append(plan_loads(connection, layer, state, federal_only=federal_only))
            except LoadError as error:
                problems.append(str(error))

    if problems:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, problems)

    try:
        run_ids = queue_runs(engine, plans)
    except LoadAlreadyActiveError as error:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_CONTENT, error.problems) from error
    background_tasks.add_task(run_background_loads, engine, plans, run_ids)
    return LoadsStarted(
        loads=[
            LoadRequest(layer=layer, state=state, federal_only=federal_only)
            for (layer, state), federal_only in pairs.items()
        ]
    )


@router.post("/loads/{run_id}/cancel", status_code=status.HTTP_202_ACCEPTED)
def cancel_running_load(run_id: int, engine: ReferenceEngine) -> None:
    """Cancel a queued or running load, the **Cancel** button. Returns right away.

    A queued load is recorded as ``canceled`` at once and never starts. A running load
    stops at its next download piece or progress report, or at once while a GDAL tool
    runs, and is recorded as ``canceled``. Either way its layer's rows are unchanged. A
    load that has started swapping finishes instead.

    Args:
        run_id: The load's ``public.load_runs`` row.
        engine: Engine for the reference database.

    Raises:
        HTTPException: 404 when there's no such load, 409 when it isn't queued or running,
            or has started swapping.
    """
    with Session(engine) as session:
        run = session.get(LoadRun, run_id)
    if run is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"There's no load {run_id}.")
    if not cancel_run(engine, run_id):
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"Load {run_id} isn't queued or running, or has started swapping.",
        )


@router.get("/sources")
def list_sources(engine: ReferenceEngine) -> list[SourceRead]:
    """List every source, by layer, federal first, then by state.

    Args:
        engine: Engine for the reference database.

    Returns:
        All ``public.sources`` rows.
    """
    query = select(Source).order_by(Source.layer, Source.state.nulls_first())
    with Session(engine) as session:
        return [SourceRead.model_validate(source) for source in session.scalars(query)]


def require_source_maintainer(request: Request) -> None:
    """Require the configured maintainer credential for a Heavy classification write."""
    configured = settings.reference_source_maintainer_token
    token = request.headers.get("X-Reference-Maintainer-Token", "")
    if (
        configured is None
        or not token
        or not compare_digest(token.encode(), configured.get_secret_value().encode())
    ):
        raise HTTPException(status.HTTP_403_FORBIDDEN, "A source maintainer token is required.")


@router.post("/sources", status_code=status.HTTP_201_CREATED)
def create_source(body: SourceCreate, engine: ReferenceEngine, request: Request) -> SourceRead:
    """Add a source. A layer can have several sources for one state, such as one per county.

    Args:
        body: The new source.
        engine: Engine for the reference database.
        request: Request carrying the maintainer credential for a heavy source.

    Returns:
        The saved source.

    Raises:
        HTTPException: 422 for an unknown layer or state code.
    """
    if body.is_heavy:
        require_source_maintainer(request)
    check_layer_and_state(body.layer, body.state)

    with Session(engine) as session, session.begin():
        source = Source(**body.model_dump())
        session.add(source)
        session.flush()
        session.refresh(source)
        return SourceRead.model_validate(source)


@router.patch("/sources/{source_id}")
def update_source(
    source_id: int, body: SourceUpdate, engine: ReferenceEngine, request: Request
) -> SourceRead:
    """Change a source. Only the fields sent are changed.

    Args:
        source_id: The source's id.
        body: The fields to change.
        engine: Engine for the reference database.
        request: Request carrying the maintainer credential for Heavy changes.

    Returns:
        The updated source.

    Raises:
        HTTPException: 404 when there is no source with that id.
    """
    if "is_heavy" in body.model_fields_set:
        require_source_maintainer(request)
    with Session(engine) as session, session.begin():
        source = session.get(Source, source_id)
        if source is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, f"No source with id {source_id}")
        for name, value in body.model_dump(exclude_unset=True).items():
            setattr(source, name, value)
        source.updated_at = func.now()
        session.flush()
        session.refresh(source)
        return SourceRead.model_validate(source)


def check_result(checked: CheckedLink) -> CheckResult:
    """Turn a checked link into the response the admin page reads."""
    return CheckResult(
        format=checked.format,
        layers=[CheckedLayer(name=item.name, fields=item.fields) for item in checked.layers],
    )


def stream_events(run: Callable[[Callable[[BaseModel], None]], None]) -> StreamingResponse:
    """Run a check in its own thread and stream each event it sends as one JSON line.

    Each line is sent as soon as the check sends it, instead of when the check ends.

    Args:
        run: The check. It sends each event by calling the function it's given.

    Returns:
        The streamed answer, as JSON lines (``application/x-ndjson``).
    """
    events: queue.Queue[BaseModel | None] = queue.Queue()

    def worker() -> None:
        try:
            run(events.put)
        finally:
            events.put(None)

    def lines() -> Iterator[str]:
        while (event := events.get()) is not None:
            yield event.model_dump_json(exclude_unset=True) + "\n"

    threading.Thread(target=worker, daemon=True).start()
    return StreamingResponse(lines(), media_type="application/x-ndjson")


def streamed(model: type[BaseModel]) -> dict[int | str, dict[str, Any]]:
    """The OpenAPI answer for a streamed endpoint: JSON lines, one ``model`` per line."""
    return {200: {"model": model, "content": {"application/x-ndjson": {}}}}


@router.post("/sources/check", response_class=StreamingResponse, responses=streamed(CheckEvent))
def check_source(body: CheckRequest) -> StreamingResponse:
    """Open a link and list its layers and fields, without saving anything.

    A file link is downloaded into the kept downloads folder, where the load finds it, so
    the file is downloaded only once. The answer streams back one JSON line at a time: how
    far the download is, then how far the zip is unzipped, then reading, then the result
    or why it failed.

    Args:
        body: The link to check.

    Returns:
        The streamed answer, as JSON lines (``application/x-ndjson``).

    Raises:
        HTTPException: 422 for an unknown layer or state code, before anything streams.
    """
    check_layer_and_state(body.layer, body.state)

    def run(send: Callable[[BaseModel], None]) -> None:
        def report(stage: str, done: int | None, total: int | None) -> None:
            if stage == "downloading":
                send(CheckEvent(stage="downloading", progress_done=done, progress_total=total))
            elif stage == "unzipping":
                send(CheckEvent(stage="unzipping", progress_done=done, progress_total=total))
            else:
                send(CheckEvent(stage="reading"))

        try:
            checked = check_link(
                body.layer,
                body.state,
                body.download_url,
                body.access_type,
                body.format,
                file_name=body.file_name,
                progress=report,
            )
            send(CheckEvent(stage="done", result=check_result(checked)))
        except (LoadError, httpx.HTTPError, OSError, SQLAlchemyError, ZstdError) as error:
            log.warning(
                "source_check_failed", layer=body.layer, state=body.state, **failure_details(error)
            )
            send(CheckEvent(stage="failed", error=readable_error(error)))

    return stream_events(run)


@router.post(
    "/sources/checks", response_class=StreamingResponse, responses=streamed(SourcesCheckEvent)
)
def run_source_checks(engine: ReferenceEngine) -> StreamingResponse:
    """Check every loaded layer's source for a newer file, without downloading it.

    The admin page's **Check for updates** button and the weekly scheduled job call this.
    Each answer is recorded in ``public.source_checks``. The answer streams back one JSON
    line at a time: each layer and state as it's checked, then how many were checked, or
    why the check couldn't finish.

    Args:
        engine: Engine for the reference database.

    Returns:
        The streamed answer, as JSON lines (``application/x-ndjson``).
    """

    def run(send: Callable[[BaseModel], None]) -> None:
        def report(checked: int, total: int, layer: str, state: str) -> None:
            send(
                SourcesCheckEvent(
                    stage="checking", checked=checked, total=total, layer=layer, state=state
                )
            )

        try:
            count = check_sources(engine, progress=report)
            send(SourcesCheckEvent(stage="done", checked=count, total=count))
        except (httpx.HTTPError, OSError, SQLAlchemyError) as error:
            log.error("source_checks_failed", **failure_details(error))
            send(SourcesCheckEvent(stage="failed", error=readable_error(error)))

    return stream_events(run)


@router.get("/sources/checks")
def list_source_checks(engine: ReferenceEngine) -> SourceChecksRead:
    """Read what the last change check found.

    A check counts only while it fits the layer and state's newest load and the sources it
    would load from now. Otherwise it's listed as one to check again, or left out.

    Args:
        engine: Engine for the reference database.

    Returns:
        When the last check ran, how many loaded layers and states have a check that counts
        and how many don't, and each one whose newest check found a newer file or an error,
        with when it was last loaded.
    """
    # The newest check of each set of source settings a layer and state was checked with.
    checks = (
        select(SourceCheck)
        .ext(distinct_on(SourceCheck.layer, SourceCheck.state, SourceCheck.source_signature))
        .order_by(
            SourceCheck.layer,
            SourceCheck.state,
            SourceCheck.source_signature,
            SourceCheck.checked_at.desc(),
            SourceCheck.id.desc(),
        )
        .subquery()
    )
    pulled = latest_successful_loads().subquery()
    compared = (
        select(
            checks,
            func.coalesce(checks.c.layer, pulled.c.layer).label("pair_layer"),
            func.coalesce(checks.c.state, pulled.c.state).label("pair_state"),
            pulled.c.completed_at.label("last_pulled"),
            pulled.c.source_version.label("current_version"),
            pulled.c.loaded_signature,
            pulled.c.federal_only,
            current_source_signature(
                checks.c.layer,
                checks.c.state,
                func.coalesce(pulled.c.federal_only, false()),
                require_file=True,
            ).label("current_signature"),
        )
        # Full, so loads without a check are counted too.
        .outerjoin(
            pulled,
            (checks.c.layer == pulled.c.layer) & (checks.c.state == pulled.c.state),
            full=True,
        )
        .subquery()
    )
    # One check per layer and state: the newest of the current settings, or else the newest.
    # Read observations and the corresponding installed load in one statement snapshot.
    fits = func.coalesce(compared.c.source_signature == compared.c.current_signature, false())
    query = (
        select(compared)
        .ext(distinct_on(compared.c.pair_layer, compared.c.pair_state))
        .order_by(
            compared.c.pair_layer,
            compared.c.pair_state,
            fits.desc(),
            compared.c.checked_at.desc(),
            compared.c.id.desc(),
        )
    )
    with Session(engine) as session:
        found = session.execute(query).all()
    load_count = sum(row.last_pulled is not None for row in found)
    rows = [
        row
        for row in found
        if row.current_signature is not None
        # A check without a signature is from an API that always put state sources first.
        and not (row.federal_only and row.source_signature is None)
    ]
    checked_at = max((row.checked_at for row in rows), default=None)
    checked_count = 0
    updates = []
    for row in rows:
        # A failed check, or one of an unverified load, says nothing about a later load.
        outdated = (
            row.last_pulled is not None
            and row.checked_at < row.last_pulled
            and (row.error is not None or row.loaded_signature is None)
        )
        problem = PREDATES_LOAD if outdated and row.error is not None else row.error
        observed_version_is_installed = (
            row.source_signature is not None
            and row.source_signature == row.loaded_signature
            and row.source_version is not None
            and row.source_version == row.current_version
        )
        available = row.update_available and not observed_version_is_installed
        if row.source_signature is not None and row.source_signature != row.current_signature:
            available = False
            outdated = True
            problem = (
                "The source settings changed after this check started. Check for updates again."
            )
        elif (
            problem is None
            and row.source_signature is not None
            and row.loaded_signature not in (None, row.source_signature)
        ):
            available = True
        elif (
            problem is None
            and row.source_signature is not None
            and row.loaded_signature is None
            and not available
        ):
            problem = "The installed source settings are unverified. Reload to confirm."
        elif problem is None and row.last_pulled is not None and row.checked_at < row.last_pulled:
            same_version = (
                row.source_signature is not None
                and row.source_signature == row.loaded_signature
                and row.installed_version is not None
                and row.installed_version == row.current_version
            )
            if not same_version:
                available = False
                if not observed_version_is_installed:
                    outdated = True
                    problem = PREDATES_LOAD
        checked_count += row.last_pulled is not None and not outdated
        if available or problem is not None:
            updates.append(
                SourceUpdateRead(
                    layer=row.layer,
                    state=row.state,
                    last_pulled=row.last_pulled,
                    federal_only=bool(row.federal_only),
                    error=problem,
                )
            )
    return SourceChecksRead(
        checked_at=checked_at,
        checked_count=checked_count,
        unchecked_count=load_count - checked_count,
        updates=updates,
    )
