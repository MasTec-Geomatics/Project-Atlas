"""Tests for loads waiting their turn.

- ``POST /api/v1/reference/loads`` records each load as ``queued``, so every load has a run
  id from the start, and the **Cancel** button works on a load that hasn't started yet.
- ``POST /api/v1/reference/loads/{run_id}/cancel`` on a queued load records it as
  ``canceled`` right away, and the load never starts.
- When the API starts, loads still queued are recorded as failed, the same as running ones.

The loads read from the nginx provider server's ``/slow/`` address, which sends one byte a
second (tests/nginx.conf), and that server may run only one load at a time, so the second
load waits.
"""

import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import UTC, datetime
from threading import Event
from typing import Any
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event

from src.app import app
from src.reference import load
from tests.conftest import Provider
from tests.test_reference_api import add_run
from tests.test_reference_load import add_source

client = TestClient(app)

URL = "/api/v1/reference/loads"

# Longer than any test should take, so a load that ignores its cancel fails the test.
STALL = 30.0

# Far more than the slow server sends in ``STALL`` seconds, at one byte a second.
LARGE_FILE_SIZE = 10_000

# The two layers each test loads, in the order they're asked for.
FIRST = "hydro.wetlands"
SECOND = "hydro.streams"


def statuses() -> dict[str, dict[str, Any]]:
    """Return the last load of each layer, from the loads list."""
    return {item["layer"]: item for item in client.get(URL).json()}


def wait_for(expected: dict[str, str]) -> dict[str, dict[str, Any]]:
    """Wait until each layer's last load has the expected status, and return the loads."""
    ends = time.monotonic() + STALL / 2
    while time.monotonic() < ends:
        loads = statuses()
        if {layer: item["status"] for layer, item in loads.items()} == expected:
            return loads
        time.sleep(0.1)
    raise AssertionError(f"The loads never reached {expected}; they're {statuses()}")


@contextmanager
def second_load_waiting(
    api_engine: Engine,
    provider: Provider,
    monkeypatch: pytest.MonkeyPatch,
    first: str,
) -> Iterator[dict[str, dict[str, Any]]]:
    """Press Load for two slow layers, on a server with room for one load, and yield both.

    The first load is running and the second is waiting. Leaving the block cancels both
    and waits for the Load request to finish.

    Yields:
        Each layer's load from the loads list, by layer name.
    """
    monkeypatch.setattr(load, "HOST_LOAD_LIMITS", {urlsplit(provider.slow_url).hostname: 1})
    for layer, file_name in ((first, "first.zip"), (SECOND, "second.zip")):
        (provider.folder / file_name).write_bytes(b"x" * LARGE_FILE_SIZE)
        add_source(
            api_engine,
            layer=layer,
            download_url=f"{provider.slow_url}/{file_name}",
            is_heavy=True,
        )
    pairs = [{"layer": first, "state": "TX"}, {"layer": SECOND, "state": "TX"}]

    with ThreadPoolExecutor(max_workers=1) as pool:
        loading = pool.submit(client.post, URL, json=pairs)
        try:
            yield wait_for({first: "running", SECOND: "queued"})
        finally:
            for item in statuses().values():
                client.post(f"{URL}/{item['id']}/cancel")
            loading.result(timeout=STALL)


def test_waiting_load_is_recorded_as_queued(
    api_engine: Engine, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A load waiting for room is listed as queued, with its run id, before it starts."""
    with second_load_waiting(api_engine, provider, monkeypatch, FIRST) as loads:
        waiting = loads[SECOND]

        assert waiting["id"] != loads[FIRST]["id"]
        assert (waiting["stage"], waiting["finished_at"]) == (None, None)


@pytest.mark.parametrize("first", [FIRST, load.STATES_LAYER])
def test_cancel_a_queued_load(
    api_engine: Engine, provider: Provider, monkeypatch: pytest.MonkeyPatch, first: str
) -> None:
    """Cancel records a queued load as canceled at once, and the load never starts."""
    with second_load_waiting(api_engine, provider, monkeypatch, first) as loads:
        run_id = loads[SECOND]["id"]
        link = f"{provider.slow_url}/second.zip"
        pending = load.SCHEDULER._pending[run_id]
        assert load.LINKS._users[link] == 1

        response = client.post(f"{URL}/{run_id}/cancel")
        canceled = statuses()[SECOND]

        assert statuses()[first]["status"] == "running"
        assert run_id not in load.SCHEDULER._pending
        assert run_id not in load.SCHEDULER._queue
        assert pending.future.done()
        assert pending.future.result() is None
        assert link not in load.LINKS._users

    assert response.status_code == 202
    assert (canceled["status"], canceled["error"]) == ("canceled", None)
    assert canceled["finished_at"] is not None
    assert statuses()[SECOND]["status"] == "canceled"
    assert provider.requests("second.zip") == []


def test_running_cancel_bypasses_stalled_queued_cancel(
    api_engine: Engine, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    with second_load_waiting(api_engine, provider, monkeypatch, FIRST) as loads:
        entered = Event()
        release = Event()

        def stall_queued_cancel(
            _connection: Any,
            _cursor: Any,
            statement: str,
            parameters: Any,
            _context: Any,
            _executemany: bool,
        ) -> None:
            if (
                statement.startswith("UPDATE public.load_runs")
                and isinstance(parameters, dict)
                and loads[SECOND]["id"] == parameters.get("id_1")
                and "canceled" in parameters.values()
            ):
                entered.set()
                assert release.wait(STALL)

        event.listen(api_engine, "before_cursor_execute", stall_queued_cancel)
        try:
            with ThreadPoolExecutor(max_workers=2) as pool:
                queued = pool.submit(client.post, f"{URL}/{loads[SECOND]['id']}/cancel")
                try:
                    assert entered.wait(STALL / 2)
                    running = pool.submit(client.post, f"{URL}/{loads[FIRST]['id']}/cancel")
                    assert running.result(timeout=5).status_code == 202
                finally:
                    release.set()
                assert queued.result(timeout=STALL).status_code == 202
        finally:
            event.remove(api_engine, "before_cursor_execute", stall_queued_cancel)


def test_cancel_before_background_registration(
    api_engine: Engine, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A cancel between the API's queue commit and background startup holds no links."""
    scheduler = load.LoadScheduler()
    monkeypatch.setattr(load, "SCHEDULER", scheduler)
    link = f"{provider.slow_url}/not-requested.zip"
    add_source(api_engine, layer=FIRST, download_url=link, is_heavy=True)
    with api_engine.connect() as connection:
        plan = load.plan_loads(connection, FIRST, "TX")
    [run_id] = load.queue_runs(api_engine, [plan])

    assert client.post(f"{URL}/{run_id}/cancel").status_code == 202
    load.run_loads(api_engine, [plan], [run_id])

    assert statuses()[FIRST]["status"] == "canceled"
    assert scheduler._running_heavy == 0
    assert link not in load.LINKS._users
    assert provider.requests("not-requested.zip") == []


def test_api_start_fails_queued_loads(api_engine: Engine) -> None:
    """A load still queued when the API starts is recorded as failed, like a running one."""
    add_run(api_engine, FIRST, "TX", "queued", datetime(2026, 12, 1, tzinfo=UTC))

    failed = load.fail_interrupted_runs(api_engine)

    [run] = client.get(URL).json()
    assert failed == 1
    assert (run["status"], run["error"]) == ("failed", "The API restarted during this load.")
