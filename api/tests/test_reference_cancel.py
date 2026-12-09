"""Tests for canceling a running load.

- ``POST /api/v1/reference/loads/{run_id}/cancel``: the **Cancel** button on a running
  load. Only that load stops; it's recorded as ``canceled`` and its layer is unchanged.

A load is canceled through its ``LOAD_CANCEL`` event. Downloads check it as each piece
arrives, and GDAL tools are stopped as soon as it's set. The slow server is the nginx
provider server's ``/slow/`` address, which sends one byte a second (tests/nginx.conf), so
the load is still running when it's canceled.
"""

import threading
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, inspect, select

from src.app import app
from src.reference import load
from src.reference.load import LOAD_CANCEL, LoadCanceledError, plan_loads, run_loads
from src.reference.models.public import LoadRun
from tests.conftest import Provider
from tests.test_reference_api import add_run
from tests.test_reference_deadlines import slow_file
from tests.test_reference_load import add_source

client = TestClient(app)

URL = "/api/v1/reference/loads"

# How long the tests let a load run before canceling it.
SOON = 1.0

# Longer than any test should take, so a load that ignores its cancel fails the test.
STALL = 30.0


@contextmanager
def canceled_after(seconds: float) -> Iterator[None]:
    """Cancel the code inside the block ``seconds`` from now, the way the Cancel button does."""
    cancel = threading.Event()
    timer = threading.Timer(seconds, cancel.set)
    token = LOAD_CANCEL.set(cancel)
    timer.start()
    try:
        yield
    finally:
        timer.cancel()
        LOAD_CANCEL.reset(token)


def wait_for_running_load(engine: Engine) -> int:
    """Wait until a load is recorded as running, and return its run id."""
    ends = time.monotonic() + STALL / 2
    while time.monotonic() < ends:
        with engine.connect() as connection:
            run_id = connection.scalar(select(LoadRun.id).where(LoadRun.status == "running"))
        if run_id is not None:
            return run_id
        time.sleep(0.1)
    pytest.fail("The load never started.")


def test_canceled_download_stops(provider: Provider) -> None:
    """A download stops soon after its load is canceled, and leaves no file behind."""
    url = slow_file(provider)
    started = time.monotonic()

    try:
        with canceled_after(SOON), pytest.raises(LoadCanceledError):
            load.download(url)
    finally:
        load.delete_download(url)

    assert time.monotonic() - started < STALL / 2
    assert not load.kept_download(url).exists()


@pytest.mark.parametrize("with_progress", [False, True])
def test_canceled_gdal_tool_is_stopped(
    provider: Provider, tmp_path: Path, *, with_progress: bool
) -> None:
    """A GDAL tool still reading from a slow server is stopped when its load is canceled."""
    url = slow_file(provider)
    progress: list[int] = []
    started = time.monotonic()

    with canceled_after(SOON), pytest.raises(LoadCanceledError):
        load.run_gdal(
            "ogr2ogr",
            ["-f", "GPKG", str(tmp_path / "copy.gpkg"), f"/vsicurl/{url}"],
            on_progress=(lambda done, _total: progress.append(done)) if with_progress else None,
        )

    assert time.monotonic() - started < STALL / 2


def test_cancel_a_running_load(api_engine: Engine, provider: Provider) -> None:
    """Cancel stops the load, records it as canceled, and leaves its layer unchanged."""
    url = slow_file(provider)
    add_source(api_engine, layer="hydro.wetlands", download_url=url)
    plans = [plan_loads(api_engine, "hydro.wetlands", "TX")]

    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            loading = pool.submit(run_loads, api_engine, plans)
            run_id = wait_for_running_load(api_engine)
            response = client.post(f"{URL}/{run_id}/cancel")
            # A canceled load isn't a failed one, so ``run_loads`` raises nothing.
            loading.result(timeout=STALL / 2)
    finally:
        load.delete_download(url)

    assert response.status_code == 202
    [canceled] = client.get(URL).json()
    assert (canceled["id"], canceled["status"], canceled["error"]) == (
        run_id,
        "canceled",
        None,
    )
    assert canceled["finished_at"] is not None
    assert not inspect(api_engine).has_table("wetlands", schema="hydro")


def test_cancel_a_finished_load(api_engine: Engine) -> None:
    """A load that already ended can't be canceled."""
    add_run(api_engine, "hydro.wetlands", "TX", "succeeded", datetime(2026, 11, 1, tzinfo=UTC))
    [finished] = client.get(URL).json()

    response = client.post(f"{URL}/{finished['id']}/cancel")

    assert response.status_code == 409
    assert client.get(URL).json()[0]["status"] == "succeeded"


def test_cancel_a_load_that_does_not_exist(api_engine: Engine) -> None:
    """Canceling a run id with no load is a 404."""
    response = client.post(f"{URL}/999999/cancel")

    assert response.status_code == 404
