"""Tests for running loads at the same time (ADR 0018).

Most tests replace ``run_layer`` with a stand-in that only records when each load starts
and ends, so they check the order and overlap of loads without downloading anything.
"""

import threading
import time
from collections.abc import Callable, Sequence
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine

from src.core.config import settings
from src.reference import load
from src.reference.load import Load, LoadsFailedError, run_loads

# Long enough for every load that should overlap to start, short enough to fail fast.
WAIT = 10.0

# An engine that never connects; the stand-in for run_layer never uses it.
ENGINE = create_engine("postgresql+psycopg://nobody@localhost/nothing")


def plan(layer: str, state: str, host: str, file_name: str = "data.zip") -> list[Load]:
    """Return one layer and state's loads: one file source on ``host``."""
    return [
        Load(
            layer=layer,
            state=state,
            url=f"https://{host}/{file_name}",
            access_type="file",
            format="ESRI Shapefile",
            source_layer=None,
            keep={},
            clip_to_state=False,
        )
    ]


class Timeline:
    """Record when each load starts and ends, and how many run at once.

    Attributes:
        events: ``("start" or "end", layer, state)`` in the order they happened.
        most_at_once: The most loads running at the same time, overall and per host.
    """

    def __init__(self) -> None:
        self.events: list[tuple[str, str, str]] = []
        self.most_at_once: dict[str, int] = {}
        self._running: dict[str, int] = {}
        self._lock = threading.Lock()

    def _count(self, keys: Sequence[str], change: int) -> None:
        for key in keys:
            self._running[key] = self._running.get(key, 0) + change
            self.most_at_once[key] = max(self.most_at_once.get(key, 0), self._running[key])

    def start(self, loads: Sequence[Load]) -> None:
        """Record that a load started."""
        host = loads[0].url.split("/")[2]
        with self._lock:
            self.events.append(("start", loads[0].layer, loads[0].state))
            self._count(["all", host], 1)

    def end(self, loads: Sequence[Load]) -> None:
        """Record that a load ended."""
        host = loads[0].url.split("/")[2]
        with self._lock:
            self.events.append(("end", loads[0].layer, loads[0].state))
            self._count(["all", host], -1)


@pytest.fixture
def timeline(monkeypatch: pytest.MonkeyPatch) -> tuple[Timeline, list[Callable[[], object]]]:
    """Replace ``run_layer`` with a stand-in that records each load and runs ``during``.

    Returns:
        The timeline, and a list of steps each load runs while it's "running". Tests add
        steps to it, such as waiting at a barrier.
    """
    recorded = Timeline()
    during: list[Callable[[], object]] = []

    def stand_in(_engine: Engine, loads: Sequence[Load]) -> list[tuple[str, str]]:
        recorded.start(loads)
        try:
            for step in during:
                step()
        finally:
            recorded.end(loads)
        return []

    monkeypatch.setitem(vars(load), "run_layer", stand_in)
    return recorded, during


def test_loads_from_different_links_run_together(
    timeline: tuple[Timeline, list[Callable[[], object]]],
) -> None:
    """Loads from different links on different hosts run at the same time."""
    recorded, during = timeline
    both_running = threading.Barrier(2, timeout=WAIT)
    during.append(both_running.wait)

    run_loads(ENGINE, [plan("hydro.dams", "TX", "a.test"), plan("hydro.dams", "LA", "b.test")])

    assert recorded.most_at_once["all"] == 2


def test_host_limits(
    timeline: tuple[Timeline, list[Callable[[], object]]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host with its own limit never has more loads running than that limit."""
    recorded, during = timeline
    monkeypatch.setitem(vars(load), "HOST_LOAD_LIMITS", {"one.test": 1, "two.test": 2})
    during.append(partial(time.sleep, 0.1))

    run_loads(
        ENGINE,
        [
            *(plan(f"land.layer_{number}", "TX", "one.test") for number in range(3)),
            *(plan(f"hydro.layer_{number}", "TX", "two.test") for number in range(4)),
        ],
    )

    assert recorded.most_at_once["one.test"] == 1
    assert recorded.most_at_once["two.test"] == 2


def test_total_limit_holds_across_requests(
    timeline: tuple[Timeline, list[Callable[[], object]]],
) -> None:
    """Two requests at once never run more loads together than the total limit."""
    recorded, during = timeline
    limit = settings.reference_max_loads
    at_the_limit = threading.Barrier(limit, timeout=WAIT)
    during.append(at_the_limit.wait)

    def request(state: str) -> None:
        run_loads(
            ENGINE, [plan("hydro.dams", state, f"{state}-{number}.test") for number in range(limit)]
        )

    threads = [threading.Thread(target=request, args=(state,)) for state in ("TX", "LA")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert recorded.most_at_once["all"] == limit
    assert len([event for event in recorded.events if event[0] == "end"]) == 2 * limit


def test_state_outlines_load_first(
    timeline: tuple[Timeline, list[Callable[[], object]]],
) -> None:
    """Every ``boundaries.states`` load ends before any other load in the request starts."""
    recorded, _ = timeline

    run_loads(
        ENGINE,
        [
            plan("boundaries.counties", "TX", "census.test", "county.zip"),
            plan("boundaries.states", "TX", "census.test", "state.zip"),
            plan("hydro.dams", "TX", "bts.test"),
            plan("boundaries.states", "LA", "census.test", "state.zip"),
        ],
    )

    last_outline = max(
        index
        for index, (kind, layer, _) in enumerate(recorded.events)
        if kind == "end" and layer == "boundaries.states"
    )
    first_other = min(
        index
        for index, (kind, layer, _) in enumerate(recorded.events)
        if kind == "start" and layer != "boundaries.states"
    )
    assert last_outline < first_other


def test_failed_loads_still_listed_in_request_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When loads run together, the error lists every failed load in the order asked."""

    def failing(_engine: Engine, loads: Sequence[Load]) -> list[tuple[str, str]]:
        if loads[0].state != "TX":
            raise load.LoadError("source is down")
        return []

    monkeypatch.setitem(vars(load), "run_layer", failing)

    with pytest.raises(LoadsFailedError) as raised:
        run_loads(
            ENGINE,
            [
                plan("hydro.dams", "OK", "a.test"),
                plan("hydro.dams", "TX", "b.test"),
                plan("hydro.dams", "LA", "c.test"),
            ],
        )

    assert raised.value.failed == ["hydro.dams:OK", "hydro.dams:LA"]


class CountingHandler(SimpleHTTPRequestHandler):
    """Serve files and count the GET requests, slowly enough for requests to overlap."""

    requests = 0
    count_lock = threading.Lock()

    def do_GET(self) -> None:
        """Count the request, wait a little, then serve the file."""
        with CountingHandler.count_lock:
            CountingHandler.requests += 1
        time.sleep(0.2)
        super().do_GET()

    def log_message(self, format: str, *args: Any) -> None:
        """Keep the test output quiet."""


def test_shared_link_downloads_once(tmp_path: Path) -> None:
    """Five loads asking for the same link at once download it once and share the file."""
    (tmp_path / "county.zip").write_bytes(b"county data")
    CountingHandler.requests = 0
    http_server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(CountingHandler, directory=str(tmp_path))
    )
    serving = threading.Thread(target=http_server.serve_forever, daemon=True)
    serving.start()
    url = f"http://127.0.0.1:{http_server.server_port}/county.zip"
    paths: list[Path] = []
    paths_lock = threading.Lock()

    def download() -> None:
        path, _ = load.download(url)
        with paths_lock:
            paths.append(path)

    try:
        threads = [threading.Thread(target=download) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
    finally:
        http_server.shutdown()
        http_server.server_close()
        load.delete_download(url)

    assert CountingHandler.requests == 1
    assert len(set(paths)) == 1
    assert len(paths) == 5


def test_new_users_of_a_link_wait_while_its_download_is_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request can't take a link's kept file while the last load is deleting it.

    Otherwise the new request finds the file, and the earlier one deletes it under it.
    """
    links = load.LinkUsers()
    finishing = plan("boundaries.counties", "TX", "census.test", "county.zip")
    url = finishing[0].url
    links.add([finishing])
    registered = threading.Event()
    registered_during_delete: list[bool] = []

    def register_again() -> None:
        links.add([plan("boundaries.counties", "LA", "census.test", "county.zip")])
        registered.set()

    def deleting(_key: str) -> None:
        threading.Thread(target=register_again).start()
        registered_during_delete.append(registered.wait(0.5))

    monkeypatch.setitem(vars(load), "delete_download", deleting)

    links.finish(finishing, [(url, url)], succeeded=True)

    assert registered.wait(WAIT)
    assert registered_during_delete == [False]


def test_a_busy_host_does_not_hold_up_other_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    """Loads waiting on a host at its limit don't keep another host's loads from starting.

    One request queues more loads for a limit-1 host than the whole pool has room for. A
    later request for a different host still starts while the first host is busy.
    """
    monkeypatch.setitem(vars(load), "HOST_LOAD_LIMITS", {"slow.test": 1})
    slow_started = threading.Event()
    release_slow = threading.Event()
    other_started = threading.Event()

    def stand_in(_engine: Engine, loads: Sequence[Load]) -> list[tuple[str, str]]:
        if loads[0].url.startswith("https://slow.test/"):
            slow_started.set()
            release_slow.wait(WAIT)
        else:
            other_started.set()
        return []

    monkeypatch.setitem(vars(load), "run_layer", stand_in)
    slow_plans = [
        plan(f"land.layer_{number}", "TX", "slow.test")
        for number in range(settings.reference_max_loads + 1)
    ]
    slow_request = threading.Thread(target=run_loads, args=(ENGINE, slow_plans))
    other_request = threading.Thread(
        target=run_loads, args=(ENGINE, [plan("hydro.dams", "TX", "fast.test")])
    )

    slow_request.start()
    try:
        assert slow_started.wait(WAIT)
        time.sleep(0.2)
        other_request.start()
        started_while_busy = other_started.wait(2.0)
    finally:
        release_slow.set()
        slow_request.join()
        if other_request.ident is not None:
            other_request.join()

    assert started_while_busy


def test_every_source_host_keeps_its_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A load with sources on two servers counts against both servers' limits.

    One load reads from ``mixed-a.test`` and ``mixed-b.test``; another reads only from
    ``mixed-b.test``, whose limit is 1. They never read from ``mixed-b.test`` at once.
    """
    monkeypatch.setitem(vars(load), "HOST_LOAD_LIMITS", {"mixed-b.test": 1})
    running_on_b = 0
    most_on_b = 0
    count_lock = threading.Lock()

    def stand_in(_engine: Engine, loads: Sequence[Load]) -> list[tuple[str, str]]:
        nonlocal running_on_b, most_on_b
        on_b = any(source.url.startswith("https://mixed-b.test/") for source in loads)
        with count_lock:
            running_on_b += on_b
            most_on_b = max(most_on_b, running_on_b)
        time.sleep(0.2)
        with count_lock:
            running_on_b -= on_b
        return []

    monkeypatch.setitem(vars(load), "run_layer", stand_in)
    both_hosts = [
        *plan("hydro.dams", "TX", "mixed-a.test", "dams.zip"),
        *plan("hydro.dams", "TX", "mixed-b.test", "more-dams.zip"),
    ]

    run_loads(ENGINE, [both_hosts, plan("hydro.wetlands", "TX", "mixed-b.test")])

    assert most_on_b == 1


def test_load_threads_stay_within_the_total_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """A request naming many servers never runs more threads than the total load limit.

    Each pair reads from its own server, so a thread per server would mean one thread
    per pair.
    """
    release = threading.Event()
    running = threading.Semaphore(0)

    def stand_in(_engine: Engine, _loads: Sequence[Load]) -> list[tuple[str, str]]:
        running.release()
        release.wait(WAIT)
        return []

    monkeypatch.setitem(vars(load), "run_layer", stand_in)
    limit = settings.reference_max_loads
    plans = [plan("hydro.dams", "TX", f"server-{number}.test") for number in range(50)]
    threads_before = threading.active_count()
    request = threading.Thread(target=run_loads, args=(ENGINE, plans))

    request.start()
    try:
        for _ in range(limit):
            assert running.acquire(timeout=WAIT)
        time.sleep(0.2)
        load_threads = threading.active_count() - threads_before - 1
    finally:
        release.set()
        request.join()

    assert load_threads == limit
