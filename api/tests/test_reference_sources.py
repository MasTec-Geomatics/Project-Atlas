"""Tests for the sources endpoints, used by the admin page's source forms."""

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, insert, text
from sqlalchemy import update as sql_update
from sqlalchemy.exc import DBAPIError

from src.app import app
from src.reference import load
from src.reference.load import plan_loads, run_loads
from src.reference.models.public import LoadRun, Source, SourceCheck
from tests.conftest import Provider, Share
from tests.datasets import WETLANDS, write_zip
from tests.test_reference_load import add_source, database_refuses
from tests.test_reference_share import add_well_files

client = TestClient(app)

URL = "/api/v1/reference/sources"

# What the checks endpoint answers with nothing loaded and nothing checked.
NOT_CHECKED: dict[str, Any] = {
    "checked_at": None,
    "checked_count": 0,
    "unchecked_count": 0,
    "updates": [],
}

PLACES_SOURCE: dict[str, Any] = {
    "layer": "boundaries.places",
    "download_url": "https://example.com/tl_2026_{fips}_place.zip",
    "access_type": "file",
    "format": "ESRI Shapefile",
}


def test_add_federal_and_state_sources(api_engine: Engine) -> None:
    """A layer can have a federal source and sources for each state."""
    federal = client.post(URL, json=PLACES_SOURCE)
    texas = client.post(
        URL, json={**PLACES_SOURCE, "state": "TX", "download_url": "https://tx.example.com/a.zip"}
    )

    assert federal.status_code == 201
    assert federal.json()["state"] is None
    assert texas.status_code == 201
    assert texas.json()["state"] == "TX"
    listed = client.get(URL).json()
    assert [(item["layer"], item["state"]) for item in listed] == [
        ("boundaries.places", None),
        ("boundaries.places", "TX"),
    ]


def test_many_sources_for_one_state(api_engine: Engine) -> None:
    """A layer can have several sources for one state, such as one per county."""
    first = client.post(URL, json={**PLACES_SOURCE, "state": "TX"})
    second = client.post(
        URL, json={**PLACES_SOURCE, "state": "TX", "download_url": "https://tx.example.com/b.zip"}
    )

    assert first.status_code == 201
    assert second.status_code == 201
    assert len(client.get(URL).json()) == 2


def test_add_share_source(api_engine: Engine) -> None:
    """A share source keeps its file name and layer name, each with ``{county}``."""
    response = client.post(
        URL,
        json={
            "layer": "energy.pipelines",
            "state": "TX",
            "download_url": "https://mft.rrc.texas.gov/link/pipelines",
            "access_type": "share",
            "format": "ESRI Shapefile",
            "file_name": "pipeline{county}.zip",
            "source_layer": "pipe{county}l",
        },
    )

    assert response.status_code == 201
    saved = client.get(URL).json()[0]
    assert (saved["access_type"], saved["file_name"], saved["source_layer"]) == (
        "share",
        "pipeline{county}.zip",
        "pipe{county}l",
    )


def test_unknown_layer(api_engine: Engine) -> None:
    """A source for a table that isn't a layer is rejected."""
    response = client.post(URL, json={**PLACES_SOURCE, "layer": "public.load_runs"})

    assert response.status_code == 422
    assert response.json() == {"detail": "No layer named 'public.load_runs'"}


def test_unknown_state(api_engine: Engine) -> None:
    """A state code that isn't a state is rejected."""
    response = client.post(URL, json={**PLACES_SOURCE, "state": "ZZ"})

    assert response.status_code == 422
    assert response.json() == {"detail": "Unknown state code 'ZZ'"}


def test_unknown_access_type(api_engine: Engine) -> None:
    """The access type must be file, service, or share."""
    response = client.post(URL, json={**PLACES_SOURCE, "access_type": "ftp"})

    assert response.status_code == 422


def test_edit_source(api_engine: Engine) -> None:
    """Editing a source changes only the fields sent."""
    created = client.post(URL, json=PLACES_SOURCE).json()
    new_url = "https://example.com/TIGER2027/tl_2027_{fips}_place.zip"

    response = client.patch(f"{URL}/{created['id']}", json={"download_url": new_url})

    assert response.status_code == 200
    assert response.json()["download_url"] == new_url
    assert response.json()["format"] == PLACES_SOURCE["format"]


def test_edit_missing_source(api_engine: Engine) -> None:
    """Editing a source that doesn't exist answers 404."""
    response = client.patch(f"{URL}/999999", json={"is_enabled": False})

    assert response.status_code == 404


def check_events(response_text: str) -> list[dict[str, Any]]:
    """Parse the JSON lines a check streams back."""
    return [json.loads(line) for line in response_text.splitlines()]


def test_check_bad_link(api_engine: Engine) -> None:
    """A link that can't be opened streams the reason as the last line."""
    response = client.post(
        f"{URL}/check",
        json={
            "layer": "boundaries.places",
            "state": "TX",
            "download_url": "http://127.0.0.1:9/none.zip",
        },
    )

    assert response.status_code == 200
    *_, last = check_events(response.text)
    assert last["stage"] == "failed"
    assert last["error"]


def test_check_unknown_layer(api_engine: Engine) -> None:
    """An unknown layer answers 422 before anything is checked."""
    response = client.post(
        f"{URL}/check",
        json={"layer": "nope", "state": "TX", "download_url": "https://example.com/a.zip"},
    )

    assert response.status_code == 422


def stage_order(events: list[dict[str, Any]]) -> list[str]:
    """The stages streamed, each listed once per run of repeats."""
    stages = [event["stage"] for event in events]
    return [stage for index, stage in enumerate(stages) if index == 0 or stages[index - 1] != stage]


def test_check_streams_progress_then_the_result(api_engine: Engine, provider: Provider) -> None:
    """A link check streams the download, then the unzip, then reading, then the result."""
    write_zip(provider.folder, "wetlands", WETLANDS)
    size = (provider.folder / "wetlands.zip").stat().st_size

    response = client.post(
        f"{URL}/check",
        json={
            "layer": "hydro.wetlands",
            "state": "TX",
            "download_url": f"{provider.url}/wetlands.zip",
        },
    )

    assert response.headers["content-type"].startswith("application/x-ndjson")
    events = check_events(response.text)
    assert stage_order(events) == ["downloading", "unzipping", "reading", "done"]
    downloaded = [event for event in events if event["stage"] == "downloading"][-1]
    assert (downloaded["progress_done"], downloaded["progress_total"]) == (size, size)
    assert events[-1] == {
        "stage": "done",
        "result": {
            "format": "ESRI Shapefile",
            "layers": [{"name": "wetlands", "fields": ["ATTRIBUTE", "WETLAND_TY", "ACRES"]}],
        },
    }


def test_check_passes_the_share_file_name(api_engine: Engine, share: Share, tmp_path: Path) -> None:
    """A share link check opens the first file matching its file name."""
    add_well_files(share, tmp_path)

    response = client.post(
        f"{URL}/check",
        json={
            "layer": "energy.oilgas_wells",
            "state": "TX",
            "download_url": share.url,
            "access_type": "share",
            "format": "ESRI Shapefile",
            "file_name": "well{county}.zip",
        },
    )

    assert response.status_code == 200
    assert check_events(response.text)[-1]["stage"] == "done"
    assert share.downloads() == ["well001.zip"]


def add_run(engine: Engine, layer: str, state: str, finished: datetime) -> int:
    """Insert one successful ``public.load_runs`` row and return its id."""
    with engine.begin() as connection:
        return connection.execute(
            insert(LoadRun)
            .values(
                layer=layer,
                state=state,
                status="succeeded",
                started_at=finished,
                finished_at=finished,
            )
            .returning(LoadRun.id)
        ).scalar_one()


def add_check(
    engine: Engine,
    layer: str,
    state: str,
    checked: datetime,
    *,
    run_id: int | None,
    update: bool,
    error: str | None,
) -> None:
    """Insert one ``public.source_checks`` row."""
    with engine.begin() as connection:
        connection.execute(
            insert(SourceCheck).values(
                layer=layer,
                state=state,
                checked_at=checked,
                update_available=update,
                error=error,
                load_run_id=run_id,
            )
        )


def load_wetlands(engine: Engine, provider: Provider, states: list[str]) -> None:
    """Serve a wetlands file, add its source, and load it for each state."""
    write_zip(provider.folder, "wetlands", WETLANDS)
    add_source(engine, layer="hydro.wetlands", download_url=f"{provider.url}/wetlands.zip")
    run_loads(engine, [plan_loads(engine, "hydro.wetlands", state) for state in states])


def test_run_source_checks_streams_each_source(api_engine: Engine, provider: Provider) -> None:
    """Check for updates streams each loaded layer and state as it's checked, then the count."""
    load_wetlands(api_engine, provider, ["NC", "TX"])

    response = client.post(f"{URL}/checks")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("application/x-ndjson")
    assert check_events(response.text) == [
        {"stage": "checking", "checked": 0, "total": 2, "layer": "hydro.wetlands", "state": "NC"},
        {"stage": "checking", "checked": 1, "total": 2, "layer": "hydro.wetlands", "state": "TX"},
        {"stage": "done", "checked": 2, "total": 2},
    ]


@pytest.mark.parametrize("access_type", ["file", "service", "share"])
def test_federal_only_load_is_checked_against_the_federal_source(
    api_engine: Engine, provider: Provider, access_type: str
) -> None:
    """After a federal-only load, the state's own source isn't checked, whatever its type."""
    write_zip(provider.folder, "wetlands", WETLANDS)
    add_source(api_engine, layer="hydro.wetlands", download_url=f"{provider.url}/wetlands.zip")
    add_source(
        api_engine,
        layer="hydro.wetlands",
        state="TX",
        access_type=access_type,
        download_url=f"{provider.url}/texas.zip",
    )
    run_loads(api_engine, [plan_loads(api_engine, "hydro.wetlands", "TX", federal_only=True)])

    response = client.post(f"{URL}/checks")

    assert check_events(response.text)[-1] == {"stage": "done", "checked": 1, "total": 1}
    assert client.get(f"{URL}/checks").json()["updates"] == []
    assert provider.requests("texas.zip") == []


def test_run_source_checks_with_nothing_loaded(api_engine: Engine) -> None:
    """With no layer loaded yet, the check ends right away with nothing checked."""
    response = client.post(f"{URL}/checks")

    assert check_events(response.text) == [{"stage": "done", "checked": 0, "total": 0}]


def test_run_source_checks_failure(api_engine: Engine, provider: Provider) -> None:
    """A check that can't finish streams the reason as the last line."""
    load_wetlands(api_engine, provider, ["TX"])

    with database_refuses(api_engine, "public.source_checks", "INSERT", "true"):
        response = client.post(f"{URL}/checks")

    *_, last = check_events(response.text)
    assert last["stage"] == "failed"
    assert "the database refused this write" in last["error"]


def test_updates_from_the_last_check(api_engine: Engine) -> None:
    """Only the layers whose last check found an update or an error are listed."""
    pulled = datetime(2026, 11, 1, tzinfo=UTC)
    states_tx = add_run(api_engine, "boundaries.states", "TX", pulled)
    states_la = add_run(api_engine, "boundaries.states", "LA", pulled)
    wetlands = add_run(api_engine, "hydro.wetlands", "TX", pulled)
    first = datetime(2026, 11, 2, tzinfo=UTC)
    last = datetime(2026, 11, 9, tzinfo=UTC)
    for layer, state, checked, run_id, update, error in (
        ("boundaries.states", "TX", first, states_tx, False, None),
        ("boundaries.states", "TX", last, states_tx, True, None),
        ("boundaries.states", "LA", last, states_la, False, None),
        ("hydro.wetlands", "TX", last, wetlands, False, "HTTP 404"),
    ):
        add_check(api_engine, layer, state, checked, run_id=run_id, update=update, error=error)

    response = client.get(f"{URL}/checks")

    pulled_text = "2026-11-01T00:00:00Z"
    assert response.json() == {
        "checked_at": "2026-11-09T00:00:00Z",
        "checked_count": 3,
        "unchecked_count": 0,
        "updates": [
            {
                "layer": "boundaries.states",
                "state": "TX",
                "last_pulled": pulled_text,
                "error": None,
            },
            {
                "layer": "hydro.wetlands",
                "state": "TX",
                "last_pulled": pulled_text,
                "error": "HTTP 404",
            },
        ],
    }


def test_load_during_a_check_drops_its_result(api_engine: Engine, provider: Provider) -> None:
    """A check that started before a load finished says nothing about the new load."""
    load_wetlands(api_engine, provider, ["TX"])
    (provider.folder / "wetlands.zip").unlink()
    load.check_sources(api_engine)
    assert len(client.get(f"{URL}/checks").json()["updates"]) == 1

    def load_again(*_: object) -> None:
        """Finish another load once the check has read which loads to check."""
        add_run(api_engine, "hydro.wetlands", "TX", datetime.now(UTC))

    load.check_sources(api_engine, progress=load_again)

    found = client.get(f"{URL}/checks").json()
    assert found["checked_at"] is not None
    assert (found["checked_count"], found["unchecked_count"], found["updates"]) == (0, 1, [])


def test_result_is_dropped_once_there_is_no_file_to_check(
    api_engine: Engine, provider: Provider
) -> None:
    """After its source is disabled, the next check stops counting the load's old result."""
    load_wetlands(api_engine, provider, ["TX"])
    (provider.folder / "wetlands.zip").unlink()
    load.check_sources(api_engine)
    assert client.get(f"{URL}/checks").json()["checked_count"] == 1
    [source] = client.get(URL).json()
    client.patch(f"{URL}/{source['id']}", json={"is_enabled": False})

    assert load.check_sources(api_engine) == 0

    assert client.get(f"{URL}/checks").json() == {**NOT_CHECKED, "unchecked_count": 1}


@pytest.mark.parametrize("enabled_first", [True, False])
def test_slow_check_does_not_undo_a_newer_one(
    api_engine: Engine,
    provider: Provider,
    monkeypatch: pytest.MonkeyPatch,
    *,
    enabled_first: bool,
) -> None:
    """A source is switched on or off, and checked again, while an older check is running."""
    load_wetlands(api_engine, provider, ["TX"])
    [wetlands] = client.get(URL).json()
    # A second loaded layer, so the older check has a link to wait for either way.
    add_source(api_engine, layer="hydro.streams", download_url=f"{provider.url}/streams.zip")
    add_run(api_engine, "hydro.streams", "TX", datetime(2026, 12, 1, tzinfo=UTC))
    client.patch(f"{URL}/{wetlands['id']}", json={"is_enabled": enabled_first})
    ask = load.current_version
    newer: list[int] = []

    def switch_and_check_again(url: str) -> tuple[str | None, str | None]:
        """Run a whole newer check while the older one waits for its first answer."""
        monkeypatch.setattr(load, "current_version", ask)
        client.patch(f"{URL}/{wetlands['id']}", json={"is_enabled": not enabled_first})
        newer.append(load.check_sources(api_engine))
        return ask(url)

    monkeypatch.setattr(load, "current_version", switch_and_check_again)

    assert load.check_sources(api_engine) == 1

    assert newer == [1 if enabled_first else 2]
    checks = client.get(f"{URL}/checks").json()
    assert checks["checked_count"] == newer[0]
    assert checks["unchecked_count"] == 2 - newer[0]


def test_result_is_dropped_when_the_link_changes_meanwhile(
    api_engine: Engine, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An answer from a link that was replaced during the check isn't saved."""
    load_wetlands(api_engine, provider, ["TX"])
    [source] = client.get(URL).json()

    def replace_link(_url: str) -> tuple[str | None, str | None]:
        new_link = {"download_url": f"{provider.url}/new.zip"}
        assert client.patch(f"{URL}/{source['id']}", json=new_link).is_success
        return "old link's version", None

    monkeypatch.setattr(load, "current_version", replace_link)

    assert load.check_sources(api_engine) == 0

    assert client.get(f"{URL}/checks").json() == {**NOT_CHECKED, "unchecked_count": 1}


def test_answer_asked_later_counts(
    api_engine: Engine, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A check that asked first but saved last doesn't hide the newer check's update."""
    load_wetlands(api_engine, provider, ["TX"])
    ask = load.current_version

    def newer_check_finishes_first(url: str) -> tuple[str | None, str | None]:
        """Answer with the loaded version, after a newer check saved a newer version."""
        answer = ask(url)
        monkeypatch.setattr(load, "current_version", lambda _url: ("newer version", None))
        assert load.check_sources(api_engine) == 1
        return answer

    monkeypatch.setattr(load, "current_version", newer_check_finishes_first)

    assert load.check_sources(api_engine) == 1

    [update_found] = client.get(f"{URL}/checks").json()["updates"]
    assert (update_found["layer"], update_found["error"]) == ("hydro.wetlands", None)


def test_sources_cannot_be_edited_while_a_check_saves(
    api_engine: Engine, provider: Provider
) -> None:
    """An edit can't land between the check's last look at the sources and its save."""
    load_wetlands(api_engine, provider, ["TX"])
    refused: list[str | None] = []

    def edit_source(*args: Any) -> None:
        """Try to edit the source right before the results are inserted."""
        if "INSERT INTO public.source_checks" not in args[2]:
            return
        with api_engine.connect() as connection:
            connection.execute(text("SET LOCAL lock_timeout = '100ms'"))
            with pytest.raises(DBAPIError) as error:
                connection.execute(sql_update(Source).values(is_enabled=False))
            refused.append(getattr(error.value.orig, "sqlstate", None))

    event.listen(api_engine, "before_cursor_execute", edit_source)
    try:
        assert load.check_sources(api_engine) == 1
    finally:
        event.remove(api_engine, "before_cursor_execute", edit_source)

    assert refused == ["55P03"]


def test_check_without_its_load_is_not_shown(api_engine: Engine) -> None:
    """A check from an API that didn't record the load counts as not checked."""
    when = datetime(2026, 11, 1, tzinfo=UTC)
    add_run(api_engine, "hydro.wetlands", "TX", when)
    add_check(api_engine, "hydro.wetlands", "TX", when, run_id=None, update=True, error=None)

    assert client.get(f"{URL}/checks").json() == {**NOT_CHECKED, "unchecked_count": 1}


def test_no_checks_yet(api_engine: Engine) -> None:
    """Before the first check, there's no check time and nothing to list."""
    assert client.get(f"{URL}/checks").json() == NOT_CHECKED
