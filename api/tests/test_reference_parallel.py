"""Tests for running loads at the same time (ADR 0018).

The loads really run: they download from the provider server's paced address, which sends
1 KB a second, so each load runs long enough for others to overlap it. The database records
when each load starts and ends: a trigger copies every ``public.load_runs`` write, with the
database's clock, into a table the test reads afterwards.
"""

import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine, text

from src.core.config import settings
from src.reference import load
from src.reference.load import LoadsFailedError, plan_loads, run_loads
from src.reference.state_codes import STATE_NAMES
from tests.conftest import Provider
from tests.test_reference_load import (
    COUNTIES,
    STATES,
    WETLANDS,
    add_source,
    rows,
    write_zip,
)


@dataclass(frozen=True)
class Run:
    """When one load ran, from the database's clock.

    Attributes:
        layer: The layer.
        state: The state.
        started: When its ``load_runs`` row was written as running.
        ended: When its row was written as succeeded or failed.
    """

    layer: str
    state: str
    started: datetime
    ended: datetime


def as_time(value: object) -> datetime:
    """Return a ``timestamptz`` value read from the database as a ``datetime``."""
    assert isinstance(value, datetime)
    return value


@contextmanager
def recorded_runs(engine: Engine) -> Iterator[list[Run]]:
    """Record when each load starts and ends, as the database sees its ``load_runs`` writes.

    Args:
        engine: Engine for the test reference database.

    Yields:
        A list that's filled, when the block ends, with each load's run.
    """
    with engine.begin() as connection:
        connection.execute(
            text(
                "CREATE TABLE public.load_run_times (id bigserial PRIMARY KEY, run_id bigint, "
                "layer text, state text, status text, at timestamptz)"
            )
        )
        connection.execute(
            text(
                "CREATE FUNCTION public.copy_load_run_time() RETURNS trigger LANGUAGE plpgsql "
                "AS $$ BEGIN INSERT INTO public.load_run_times (run_id, layer, state, status, at) "
                "VALUES (NEW.id, NEW.layer, NEW.state, NEW.status, clock_timestamp()); "
                "RETURN NEW; END $$"
            )
        )
        connection.execute(
            text(
                "CREATE TRIGGER copy_load_run_time AFTER INSERT OR UPDATE OF status "
                "ON public.load_runs FOR EACH ROW EXECUTE FUNCTION public.copy_load_run_time()"
            )
        )
    runs: list[Run] = []
    try:
        yield runs
        times = rows(
            engine,
            text(
                "SELECT layer, state, min(at), max(at) FROM public.load_run_times "
                "GROUP BY run_id, layer, state ORDER BY min(at)"
            ),
        )
        runs.extend(
            Run(str(layer), str(state), as_time(started), as_time(ended))
            for layer, state, started, ended in times
        )
    finally:
        with engine.begin() as connection:
            connection.execute(text("DROP TRIGGER copy_load_run_time ON public.load_runs"))
            connection.execute(text("DROP FUNCTION public.copy_load_run_time()"))
            connection.execute(text("DROP TABLE public.load_run_times"))


# Every state code, so a test can take as many states as the configured limits need.
STATE_CODES = sorted(STATE_NAMES)


def host_of(url: str) -> str:
    """The host name in a link, which is what host limits go by."""
    return url.split("/")[2].split(":")[0]


def most_at_once(runs: list[Run]) -> int:
    """The most of these loads that were running at the same moment."""
    changes = sorted(
        [(run.started, 1) for run in runs] + [(run.ended, -1) for run in runs],
        key=lambda change: (change[0], change[1]),
    )
    running = most = 0
    for _, change in changes:
        running += change
        most = max(most, running)
    return most


def state_wetlands(engine: Engine, folder: Path, base_url: str, states: list[str]) -> None:
    """Serve a wetlands file for each state and add a source for each, at ``base_url``.

    Each state has its own link, so no two loads share a download.
    """
    for state in states:
        name = f"wetlands_{state.lower()}"
        write_zip(folder, name, WETLANDS)
        add_source(
            engine, layer="hydro.wetlands", state=state, download_url=f"{base_url}/{name}.zip"
        )


def load_wetlands(engine: Engine, states: list[str]) -> None:
    """Load ``hydro.wetlands`` for the given states in one request, the way the endpoint does."""
    run_loads(engine, [plan_loads(engine, "hydro.wetlands", state) for state in states])


def test_loads_from_different_hosts_run_together(clean_engine: Engine, provider: Provider) -> None:
    """Loads from different links on different hosts run at the same time."""
    state_wetlands(clean_engine, provider.folder, provider.paced_url, ["TX"])
    state_wetlands(clean_engine, provider.folder, provider.other_host_url, ["LA"])

    with recorded_runs(clean_engine) as runs:
        load_wetlands(clean_engine, ["TX", "LA"])

    assert most_at_once(runs) == 2


def test_host_limit(
    clean_engine: Engine, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A host with its own limit never has more loads running than that limit."""
    monkeypatch.setattr(load, "HOST_LOAD_LIMITS", {host_of(provider.paced_url): 1})
    state_wetlands(clean_engine, provider.folder, provider.paced_url, ["TX", "LA", "OK"])

    with recorded_runs(clean_engine) as runs:
        load_wetlands(clean_engine, ["TX", "LA", "OK"])

    assert len(runs) == 3
    assert most_at_once(runs) == 1


def test_total_limit_holds_across_requests(
    clean_engine: Engine, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two requests at once never run more loads together than the total limit.

    Each request asks for as many loads as the total limit, on its own host name. Each
    host may run that many on its own, so only the total limit holds them back.
    """
    limit = settings.reference_max_loads
    monkeypatch.setattr(
        load,
        "HOST_LOAD_LIMITS",
        {host_of(provider.paced_url): limit, host_of(provider.other_host_url): limit},
    )
    first, second = STATE_CODES[:limit], STATE_CODES[limit : 2 * limit]
    state_wetlands(clean_engine, provider.folder, provider.paced_url, first)
    state_wetlands(clean_engine, provider.folder, provider.other_host_url, second)

    with recorded_runs(clean_engine) as runs:
        requests = [
            threading.Thread(target=load_wetlands, args=(clean_engine, states))
            for states in (first, second)
        ]
        for request in requests:
            request.start()
        for request in requests:
            request.join()

    assert len(runs) == 2 * limit
    assert most_at_once(runs) == limit


def test_state_outlines_load_first(clean_engine: Engine, provider: Provider) -> None:
    """Every ``boundaries.states`` load ends before any other load in the request starts."""
    write_zip(provider.folder, "tl_2026_us_state", STATES)
    write_zip(provider.folder, "tl_2026_us_county", COUNTIES)
    add_source(
        clean_engine,
        layer="boundaries.states",
        download_url=f"{provider.paced_url}/tl_2026_us_state.zip",
        keep={"STUSPS": ["{state}"]},
    )
    add_source(
        clean_engine,
        layer="boundaries.counties",
        download_url=f"{provider.other_host_url}/tl_2026_us_county.zip",
        keep={"STATEFP": ["{fips}"]},
    )

    with recorded_runs(clean_engine) as runs:
        run_loads(
            clean_engine,
            [
                plan_loads(clean_engine, "boundaries.counties", "TX"),
                plan_loads(clean_engine, "boundaries.states", "TX"),
                plan_loads(clean_engine, "boundaries.states", "LA"),
            ],
        )

    outlines = [run for run in runs if run.layer == "boundaries.states"]
    others = [run for run in runs if run.layer != "boundaries.states"]
    assert (len(outlines), len(others)) == (2, 1)
    assert max(run.ended for run in outlines) <= min(run.started for run in others)


def test_failed_loads_still_listed_in_request_order(
    clean_engine: Engine, provider: Provider
) -> None:
    """When loads run together, the error lists every failed load in the order asked."""
    state_wetlands(clean_engine, provider.folder, provider.paced_url, ["TX"])
    for state in ("OK", "LA"):
        add_source(
            clean_engine,
            layer="hydro.wetlands",
            state=state,
            download_url=f"{provider.url}/missing_{state.lower()}.zip",
        )

    with pytest.raises(LoadsFailedError) as raised:
        load_wetlands(clean_engine, ["OK", "TX", "LA"])

    assert raised.value.failed == ["hydro.wetlands:OK", "hydro.wetlands:LA"]


def test_shared_link_downloads_once(provider: Provider) -> None:
    """Five downloads of the same link at once fetch it once and share the file."""
    write_zip(provider.folder, "county", COUNTIES)
    url = f"{provider.paced_url}/county.zip"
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
        load.delete_download(url)

    assert len(provider.requests("county.zip")) == 1
    assert len(set(paths)) == 1
    assert len(paths) == 5


def test_a_busy_host_does_not_hold_up_other_hosts(
    clean_engine: Engine, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Loads waiting on a host at its limit don't keep another host's loads from starting.

    One request queues more loads for a limit-1 host than the whole pool has room for, so
    that host works through them one at a time. A later request for the other host name
    still runs, and finishes before the busy host gets through its queue.
    """
    other_state = STATE_CODES[-1]
    monkeypatch.setattr(
        load,
        "HOST_LOAD_LIMITS",
        {host_of(provider.paced_url): 1, host_of(provider.other_host_url): 1},
    )
    busy_states = STATE_CODES[: settings.reference_max_loads + 1]
    state_wetlands(clean_engine, provider.folder, provider.paced_url, busy_states)
    state_wetlands(clean_engine, provider.folder, provider.other_host_url, [other_state])

    with recorded_runs(clean_engine) as runs:
        busy_request = threading.Thread(target=load_wetlands, args=(clean_engine, busy_states))
        busy_request.start()
        # Give the busy request time to fill its host's one slot and queue the rest.
        time.sleep(0.5)
        load_wetlands(clean_engine, [other_state])
        busy_request.join()

    other = next(run for run in runs if run.state == other_state)
    busy_ends = [run.ended for run in runs if run.state != other_state]
    assert len(busy_ends) == len(busy_states)
    assert other.ended < max(busy_ends)


def test_every_source_host_keeps_its_limit(
    clean_engine: Engine, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A load with sources on two hosts counts against both hosts' limits.

    Texas reads from both host names; Louisiana reads only from the second, whose limit
    is 1. The two never run at once.
    """
    monkeypatch.setattr(load, "HOST_LOAD_LIMITS", {host_of(provider.other_host_url): 1})
    state_wetlands(clean_engine, provider.folder, provider.paced_url, ["TX"])
    write_zip(provider.folder, "more_wetlands_tx", WETLANDS)
    add_source(
        clean_engine,
        layer="hydro.wetlands",
        state="TX",
        download_url=f"{provider.other_host_url}/more_wetlands_tx.zip",
    )
    state_wetlands(clean_engine, provider.folder, provider.other_host_url, ["LA"])

    with recorded_runs(clean_engine) as runs:
        load_wetlands(clean_engine, ["TX", "LA"])

    assert len(runs) == 2
    assert most_at_once(runs) == 1
