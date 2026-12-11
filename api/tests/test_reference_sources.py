"""Tests for the sources endpoints, used by the admin page's source forms."""

import errno
import json
from compression.zstd import ZstdError
from datetime import UTC, datetime
from pathlib import Path
from secrets import token_urlsafe
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr
from sqlalchemy import Engine, event, func, insert, select

from src.app import app
from src.reference import api, load
from src.reference.load import plan_loads, run_loads
from src.reference.models.public import LoadRun, SourceCheck
from tests.conftest import Provider, Share
from tests.datasets import WETLANDS, write_zip
from tests.test_reference_load import add_source, database_refuses
from tests.test_reference_share import add_well_files

client = TestClient(app)

URL = "/api/v1/reference/sources"

PLACES_SOURCE: dict[str, Any] = {
    "layer": "boundaries.places",
    "download_url": "https://example.com/tl_2026_{fips}_place.zip",
    "access_type": "file",
    "format": "ESRI Shapefile",
}


NOT_CHECKED: dict[str, Any] = {
    "checked_at": None,
    "checked_count": 0,
    "unchecked_count": 0,
    "updates": [],
}


@pytest.fixture
def maintainer_headers(monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    token = token_urlsafe()
    monkeypatch.setattr(
        api,
        "settings",
        api.settings.model_copy(update={"reference_source_maintainer_token": SecretStr(token)}),
    )
    return {"X-Reference-Maintainer-Token": token}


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


def test_check_full_work_directory_reports_errno_without_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FullDirectory:
        def mkdir(self, **_options: object) -> None:
            raise OSError(errno.ENOSPC, "private detail", "/private/work-directory")

    settings = load.settings.model_copy(update={"reference_work_dir": FullDirectory()})
    monkeypatch.setattr(load, "settings", settings)
    response = client.post(
        f"{URL}/check",
        json={
            "layer": "boundaries.places",
            "state": "TX",
            "download_url": "https://example.com/a.zip",
        },
    )

    *_, last = check_events(response.text)
    assert last["stage"] == "failed"
    assert "ENOSPC" in last["error"]
    assert "No space left on device" in last["error"]
    assert "private" not in last["error"]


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


def add_check(
    engine: Engine, layer: str, state: str, checked: datetime, *, update: bool, error: str | None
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


def test_update_results_follow_the_load_mode(api_engine: Engine, provider: Provider) -> None:
    """Switching a pair's sources needs a new check, until one of the same file exists."""
    load_wetlands(api_engine, provider, ["TX"])
    write_zip(provider.folder, "texas", WETLANDS)
    add_source(
        api_engine, layer="hydro.wetlands", state="TX", download_url=f"{provider.url}/texas.zip"
    )
    for federal_only, checked in ((True, 0), (False, 0), (True, 1)):
        plan = plan_loads(api_engine, "hydro.wetlands", "TX", federal_only=federal_only)
        run_loads(api_engine, [plan])
        before = client.get(f"{URL}/checks").json()
        assert (before["checked_count"], before["unchecked_count"]) == (checked, 1 - checked)

        assert load.check_sources(api_engine) == 1

        after = client.get(f"{URL}/checks").json()
        assert (after["checked_count"], after["unchecked_count"]) == (1, 0)
        assert after["updates"] == []


def test_check_planned_for_the_old_mode_does_not_hide_a_newer_result(
    api_engine: Engine, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A state-source check that ends after a federal-only load and its check is passed over."""
    load_wetlands(api_engine, provider, [])
    write_zip(provider.folder, "texas", WETLANDS)
    add_source(
        api_engine, layer="hydro.wetlands", state="TX", download_url=f"{provider.url}/texas.zip"
    )
    run_loads(api_engine, [plan_loads(api_engine, "hydro.wetlands", "TX")])
    ask = load.current_version

    def switch_mode_first(url: str, retry_until: float) -> tuple[str | None, str | None, datetime]:
        """Load federal-only and check that, before the older check asks the state source."""
        monkeypatch.setattr(load, "current_version", ask)
        plan = plan_loads(api_engine, "hydro.wetlands", "TX", federal_only=True)
        run_loads(api_engine, [plan])
        assert load.check_sources(api_engine) == 1
        return ask(url, retry_until)

    monkeypatch.setattr(load, "current_version", switch_mode_first)
    assert load.check_sources(api_engine) == 1

    checks = client.get(f"{URL}/checks").json()
    assert (checks["checked_count"], checks["unchecked_count"]) == (1, 0)
    assert checks["updates"] == []


def test_failed_check_counts_only_for_the_load_before_it(
    api_engine: Engine, provider: Provider
) -> None:
    """After a reload, a check that failed before it asks for a new one."""
    load_wetlands(api_engine, provider, ["TX"])
    (provider.folder / "wetlands.zip").unlink()
    assert load.check_sources(api_engine) == 1
    before = client.get(f"{URL}/checks").json()
    assert (before["checked_count"], before["unchecked_count"]) == (1, 0)

    write_zip(provider.folder, "wetlands", WETLANDS)
    run_loads(api_engine, [plan_loads(api_engine, "hydro.wetlands", "TX")])

    after = client.get(f"{URL}/checks").json()
    assert (after["checked_count"], after["unchecked_count"]) == (0, 1)
    [outdated] = after["updates"]
    assert "predates the latest load" in outdated["error"]


def test_update_says_whether_the_load_was_federal_only(
    api_engine: Engine, provider: Provider
) -> None:
    """An update for a federal-only load says so, so it can be loaded the same way again."""
    load_wetlands(api_engine, provider, ["LA"])
    plan = plan_loads(api_engine, "hydro.wetlands", "TX", federal_only=True)
    run_loads(api_engine, [plan])
    [source] = client.get(URL).json()
    client.patch(f"{URL}/{source['id']}", json={"source_layer": "wetlands"})

    load.check_sources(api_engine)

    updates = client.get(f"{URL}/checks").json()["updates"]
    assert [(row["state"], row["federal_only"], row["error"]) for row in updates] == [
        ("LA", False, None),
        ("TX", True, None),
    ]


def test_check_by_an_older_api_does_not_count_for_a_federal_only_load(
    api_engine: Engine, provider: Provider
) -> None:
    """A check with no source fingerprint may have asked the state's own source."""
    load_wetlands(api_engine, provider, [])
    plan = plan_loads(api_engine, "hydro.wetlands", "TX", federal_only=True)
    run_loads(api_engine, [plan])
    add_check(api_engine, "hydro.wetlands", "TX", datetime.now(UTC), update=True, error=None)

    assert client.get(f"{URL}/checks").json() == {**NOT_CHECKED, "unchecked_count": 1}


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
    for layer in ("boundaries.states", "hydro.wetlands"):
        add_source(api_engine, layer=layer, download_url="https://example.test/file.zip")
    pulled = datetime(2026, 11, 1, tzinfo=UTC)
    with api_engine.begin() as connection:
        connection.execute(
            insert(LoadRun).values(
                layer="boundaries.states",
                state="TX",
                status="succeeded",
                started_at=pulled,
                finished_at=pulled,
            )
        )
    first = datetime(2026, 11, 2, tzinfo=UTC)
    last = datetime(2026, 11, 9, tzinfo=UTC)
    add_check(api_engine, "boundaries.states", "TX", first, update=False, error=None)
    add_check(api_engine, "boundaries.states", "TX", last, update=True, error=None)
    add_check(api_engine, "boundaries.states", "LA", last, update=False, error=None)
    add_check(api_engine, "hydro.wetlands", "TX", last, update=False, error="HTTP 404")

    statements: list[str] = []

    def capture(_conn, _cursor, statement: str, _params, _context, _many) -> None:
        statements.append(statement)

    event.listen(api_engine, "before_cursor_execute", capture)
    try:
        response = client.get(f"{URL}/checks")
    finally:
        event.remove(api_engine, "before_cursor_execute", capture)

    assert len(statements) == 1
    assert "source_checks" in statements[0]
    assert "load_runs" in statements[0]

    assert response.json() == {
        "checked_at": "2026-11-09T00:00:00Z",
        "checked_count": 1,
        "unchecked_count": 0,
        "updates": [
            {
                "layer": "boundaries.states",
                "state": "TX",
                "last_pulled": "2026-11-01T00:00:00Z",
                "federal_only": False,
                "error": None,
            },
            {
                "layer": "hydro.wetlands",
                "state": "TX",
                "last_pulled": None,
                "federal_only": False,
                "error": "HTTP 404",
            },
        ],
    }


def test_no_checks_yet(api_engine: Engine) -> None:
    """Before the first check, there's no check time and nothing to list."""
    assert client.get(f"{URL}/checks").json() == NOT_CHECKED


@pytest.mark.parametrize("loaded_during_probe", [False, True])
def test_probe_compares_against_load_completed_during_scan(
    api_engine: Engine, monkeypatch: pytest.MonkeyPatch, *, loaded_during_probe: bool
) -> None:
    layer = "hydro.wetlands"
    add_source(api_engine, layer=layer, download_url="https://example.test/wetlands.zip")

    def add_success(version: str, day: int) -> None:
        at = datetime(2026, 12, day, tzinfo=UTC)
        with api_engine.begin() as connection:
            connection.execute(
                insert(LoadRun).values(
                    layer=layer,
                    state="TX",
                    status="succeeded",
                    source_version=version,
                    source_signature=load.find_sources_with_signature(api_engine, layer, "TX")[1],
                    started_at=at,
                    finished_at=at,
                )
            )

    add_success('"v1"', 1)

    def observe(_url: str, _retry_until: float) -> tuple[str, None, datetime]:
        if loaded_during_probe:
            add_success('"v2"', 2)
        return '"v2"', None, datetime.now(UTC)

    monkeypatch.setattr(load, "current_version", observe)
    assert load.check_sources(api_engine) == 1
    assert bool(client.get(f"{URL}/checks").json()["updates"]) is not loaded_during_probe


def test_delayed_scan_publication_keeps_newer_observation_visible(
    api_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    for layer in ("boundaries.states", "hydro.wetlands"):
        add_source(api_engine, layer=layer, download_url=f"https://example.test/{layer}.zip")
        with api_engine.begin() as connection:
            connection.execute(
                insert(LoadRun).values(
                    layer=layer,
                    state="TX",
                    status="succeeded",
                    source_version='"v1"',
                    source_signature=load.find_sources_with_signature(api_engine, layer, "TX")[1],
                )
            )

    nested = False

    def observe(url: str, _retry_until: float) -> tuple[str, None, datetime]:
        nonlocal nested
        if "boundaries.states" in url:
            return ('"v2"' if nested else '"v1"'), None, datetime.now(UTC)
        if not nested:
            nested = True
            assert load.check_sources(api_engine) == 2
        return '"v1"', None, datetime.now(UTC)

    monkeypatch.setattr(load, "current_version", observe)
    assert load.check_sources(api_engine) == 2
    assert [row["layer"] for row in client.get(f"{URL}/checks").json()["updates"]] == [
        "boundaries.states"
    ]


@pytest.mark.parametrize("load_before_publication", [False, True])
def test_newer_load_suppresses_older_provider_observation(
    api_engine: Engine, monkeypatch: pytest.MonkeyPatch, *, load_before_publication: bool
) -> None:
    layer = "boundaries.states"

    def add_success(pair: str, version: str) -> None:
        with api_engine.begin() as connection:
            connection.execute(
                insert(LoadRun).values(
                    layer=pair,
                    state="TX",
                    status="succeeded",
                    source_version=version,
                    source_signature=load.find_sources_with_signature(api_engine, pair, "TX")[1],
                    finished_at=func.clock_timestamp(),
                )
            )

    for pair in (layer, "hydro.wetlands"):
        add_source(api_engine, layer=pair, download_url=f"https://example.test/{pair}.zip")
        add_success(pair, '"v1"')

    def observe(url: str, _retry_until: float) -> tuple[str, None, datetime]:
        if layer in url:
            return ('"v1"' if load_before_publication else '"v2"'), None, datetime.now(UTC)
        if load_before_publication:
            add_success(layer, '"v2"')
        return '"v1"', None, datetime.now(UTC)

    monkeypatch.setattr(load, "current_version", observe)
    assert load.check_sources(api_engine) == 2

    with api_engine.connect() as connection:
        stored = connection.scalar(
            select(SourceCheck.update_available).where(SourceCheck.layer == layer)
        )
    assert stored is not load_before_publication
    if not load_before_publication:
        assert len(client.get(f"{URL}/checks").json()["updates"]) == 1
        add_success(layer, '"v2"')
    updates = client.get(f"{URL}/checks").json()["updates"]
    if load_before_publication:
        assert len(updates) == 1
        assert updates[0]["layer"] == layer
        assert "Check for updates again" in updates[0]["error"]
    else:
        assert updates == []


@pytest.mark.parametrize("reload_before_publication", [False, True])
def test_source_update_survives_same_version_reload(
    api_engine: Engine, monkeypatch: pytest.MonkeyPatch, *, reload_before_publication: bool
) -> None:
    layer = "boundaries.states"

    def installed(pair: str, version: str) -> None:
        with api_engine.begin() as connection:
            connection.execute(
                insert(LoadRun).values(
                    layer=pair,
                    state="TX",
                    status="succeeded",
                    source_version=version,
                    source_signature=load.find_sources_with_signature(api_engine, pair, "TX")[1],
                    finished_at=func.clock_timestamp(),
                )
            )

    for pair in (layer, "hydro.wetlands"):
        add_source(api_engine, layer=pair, download_url=f"https://example.test/{pair}.zip")
        installed(pair, '"v1"')

    def observe(url: str, _retry_until: float) -> tuple[str, None, datetime]:
        if layer in url:
            return '"v2"', None, datetime.now(UTC)
        if reload_before_publication:
            installed(layer, '"v1"')
        return '"v1"', None, datetime.now(UTC)

    monkeypatch.setattr(load, "current_version", observe)
    assert load.check_sources(api_engine) == 2
    if not reload_before_publication:
        installed(layer, '"v1"')
    updates = client.get(f"{URL}/checks").json()["updates"]
    assert [(update["layer"], update["error"]) for update in updates] == [(layer, None)]

    installed(layer, '"v3"')
    updates = client.get(f"{URL}/checks").json()["updates"]
    assert len(updates) == 1
    assert "Check for updates again" in updates[0]["error"]


def test_check_link_reports_zstandard_extraction_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def unreadable(*_args: object, **_kwargs: object) -> None:
        raise ZstdError("private decoder detail")

    monkeypatch.setattr(api, "check_link", unreadable)
    response = client.post(
        f"{URL}/check",
        json={
            "layer": "boundaries.places",
            "state": "TX",
            "download_url": "https://example.com/a.zip",
        },
    )
    assert check_events(response.text) == [
        {"stage": "failed", "error": "The provider returned malformed data. Check the source link."}
    ]


def test_get_clears_notice_when_observed_version_is_already_installed(api_engine: Engine) -> None:
    layer = "hydro.wetlands"
    add_source(api_engine, layer=layer, download_url="https://example.test/file.zip")
    signature = load.find_sources_with_signature(api_engine, layer, "TX")[1]
    finished = datetime(2026, 12, 8, tzinfo=UTC)
    observed = datetime(2026, 12, 9, tzinfo=UTC)
    with api_engine.begin() as connection:
        connection.execute(
            insert(LoadRun).values(
                layer=layer,
                state="TX",
                status="succeeded",
                source_version='"v2"',
                source_signature=signature,
                started_at=finished,
                finished_at=finished,
            )
        )
        connection.execute(
            insert(SourceCheck).values(
                layer=layer,
                state="TX",
                source_version='"v2"',
                source_signature=signature,
                installed_version='"v1"',
                checked_at=observed,
                update_available=True,
            )
        )

    assert client.get(f"{URL}/checks").json()["updates"] == []


@pytest.mark.parametrize("changed_during_probe", [False, True])
def test_source_check_is_unverified_after_url_replacement(
    api_engine: Engine, monkeypatch: pytest.MonkeyPatch, *, changed_during_probe: bool
) -> None:
    layer = "hydro.wetlands"
    old_url = "https://example.test/old.zip"
    new_url = "https://example.test/new.zip"
    source = client.post(URL, json={**PLACES_SOURCE, "layer": layer, "download_url": old_url})

    def installed(version: str) -> None:
        with api_engine.begin() as connection:
            connection.execute(
                insert(LoadRun).values(
                    layer=layer,
                    state="TX",
                    status="succeeded",
                    source_version=version,
                    source_signature=load.find_sources_with_signature(api_engine, layer, "TX")[1],
                    finished_at=func.clock_timestamp(),
                )
            )

    def replace() -> None:
        assert client.patch(
            f"{URL}/{source.json()['id']}", json={"download_url": new_url}
        ).is_success
        installed('"new"')

    installed('"old"')

    def observe(url: str, _retry_until: float) -> tuple[str, None, datetime]:
        assert url == old_url
        if changed_during_probe:
            replace()
        return '"old"', None, datetime.now(UTC)

    monkeypatch.setattr(load, "current_version", observe)
    assert load.check_sources(api_engine) == 1
    with api_engine.connect() as connection:
        assert connection.scalar(select(SourceCheck.update_available)) is False
    if not changed_during_probe:
        assert client.get(f"{URL}/checks").json()["updates"] == []
        replace()

    [unverified] = client.get(f"{URL}/checks").json()["updates"]
    assert unverified["layer"] == layer
    assert "source settings changed" in unverified["error"]

    def observe_replacement(url: str, _retry_until: float) -> tuple[str, None, datetime]:
        assert url == new_url
        return '"new"', None, datetime.now(UTC)

    monkeypatch.setattr(load, "current_version", observe_replacement)
    assert load.check_sources(api_engine) == 1
    assert client.get(f"{URL}/checks").json()["updates"] == []


def test_source_signature_tracks_effective_state_override(
    api_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    layer = "hydro.wetlands"
    state_url = "https://example.test/texas.zip"
    federal = client.post(URL, json={**PLACES_SOURCE, "layer": layer}).json()
    state_source = client.post(
        URL, json={**PLACES_SOURCE, "layer": layer, "state": "TX", "download_url": state_url}
    ).json()
    with api_engine.begin() as connection:
        connection.execute(
            insert(LoadRun).values(layer=layer, state="TX", status="succeeded", source_version="v1")
        )

    def observe(url: str, _retry_until: float) -> tuple[str, None, datetime]:
        assert url == state_url
        return "v2", None, datetime.now(UTC)

    monkeypatch.setattr(load, "current_version", observe)
    assert load.check_sources(api_engine) == 1
    assert client.patch(
        f"{URL}/{federal['id']}", json={"download_url": "https://example.test/other.zip"}
    ).is_success
    [update] = client.get(f"{URL}/checks").json()["updates"]
    assert update["error"] is None

    assert client.patch(f"{URL}/{state_source['id']}", json={"is_enabled": False}).is_success
    [unverified] = client.get(f"{URL}/checks").json()["updates"]
    assert "source settings changed" in unverified["error"]


def test_old_queued_load_cannot_clear_replacement_source_notice(
    api_engine: Engine, provider: Provider
) -> None:
    layer = "hydro.wetlands"
    load_wetlands(api_engine, provider, ["TX"])
    [source] = client.get(URL).json()
    old_plan = plan_loads(api_engine, layer, "TX")
    old_runs = load.queue_runs(api_engine, [old_plan])

    # nginx serves the same version header under both distinct URLs.
    replacement = f"{source['download_url']}?replacement=1"
    assert client.patch(f"{URL}/{source['id']}", json={"download_url": replacement}).is_success
    assert load.check_sources(api_engine) == 1
    assert client.get(f"{URL}/checks").json()["updates"][0]["error"] is None

    run_loads(api_engine, [old_plan], old_runs)
    with api_engine.connect() as connection:
        installed = connection.execute(load.latest_successful_loads()).one()
        checked = connection.execute(
            select(SourceCheck.source_version, SourceCheck.source_signature)
        ).one()
    assert installed.source_version == checked.source_version
    assert installed.loaded_signature == old_plan[0].source_signature
    assert installed.loaded_signature != checked.source_signature
    assert client.get(f"{URL}/checks").json()["updates"][0]["error"] is None

    run_loads(api_engine, [plan_loads(api_engine, layer, "TX")])
    assert client.get(f"{URL}/checks").json()["updates"] == []


@pytest.mark.parametrize("mode", ["disable", "convert", "override"])
def test_check_disappears_when_pair_has_no_effective_file_source(
    api_engine: Engine, provider: Provider, mode: str
) -> None:
    load_wetlands(api_engine, provider, ["TX"])
    assert load.check_sources(api_engine) == 1
    [source] = client.get(URL).json()
    if mode == "override":
        assert client.post(
            URL,
            json={
                **PLACES_SOURCE,
                "layer": "hydro.wetlands",
                "state": "TX",
                "access_type": "service",
            },
        ).is_success
    else:
        changes = {"is_enabled": False} if mode == "disable" else {"access_type": "service"}
        assert client.patch(f"{URL}/{source['id']}", json=changes).is_success
    assert client.get(f"{URL}/checks").json() == {**NOT_CHECKED, "unchecked_count": 1}


def test_legacy_load_version_equality_does_not_verify_source(
    api_engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    layer = "hydro.wetlands"
    add_source(api_engine, layer=layer, download_url="https://example.test/file.zip")
    with api_engine.begin() as connection:
        connection.execute(
            insert(LoadRun).values(layer=layer, state="TX", status="succeeded", source_version="v1")
        )
    monkeypatch.setattr(
        load, "current_version", lambda _url, _retry: ("v1", None, datetime.now(UTC))
    )
    assert load.check_sources(api_engine) == 1
    [unverified] = client.get(f"{URL}/checks").json()["updates"]
    assert "unverified" in unverified["error"]


@pytest.mark.parametrize(
    ("changes", "requires_reload"),
    [
        ({"attribution": "Updated credit"}, False),
        ({"license": "Updated license"}, False),
        ({"is_heavy": True}, False),
        ({"source_layer": "new_layer"}, True),
        ({"keep": {"name": ["selected"]}}, True),
    ],
)
def test_only_retrieval_settings_invalidate_source_verification(
    api_engine: Engine,
    provider: Provider,
    changes: dict[str, Any],
    maintainer_headers: dict[str, str],
    *,
    requires_reload: bool,
) -> None:
    load_wetlands(api_engine, provider, ["TX"])
    assert load.check_sources(api_engine) == 1
    [source] = client.get(URL).json()
    assert client.patch(
        f"{URL}/{source['id']}", json=changes, headers=maintainer_headers
    ).is_success
    updates = client.get(f"{URL}/checks").json()["updates"]
    if requires_reload:
        assert "source settings changed" in updates[0]["error"]
    else:
        assert updates == []
    assert load.check_sources(api_engine) == 1
    updates = client.get(f"{URL}/checks").json()["updates"]
    assert bool(updates) is requires_reload
    if requires_reload:
        assert updates[0]["error"] is None


def test_create_edit_and_list_heavy_source(
    api_engine: Engine, maintainer_headers: dict[str, str]
) -> None:
    default = client.post(URL, json=PLACES_SOURCE)
    assert default.status_code == 201
    assert default.json()["is_heavy"] is False
    heavy = {**PLACES_SOURCE, "state": "TX", "is_heavy": True}
    assert client.post(URL, json=heavy).status_code == 403
    created = client.post(URL, json=heavy, headers=maintainer_headers)
    assert created.status_code == 201
    assert created.json()["is_heavy"] is True

    source_url = f"{URL}/{created.json()['id']}"
    assert client.patch(source_url, json={"is_heavy": False}).status_code == 403
    assert (
        client.patch(
            source_url,
            json={"is_heavy": False},
            headers={"X-Reference-Maintainer-Token": "wrong"},
        ).status_code
        == 403
    )
    edited = client.patch(source_url, json={"is_heavy": False}, headers=maintainer_headers)
    assert edited.status_code == 200
    assert edited.json()["is_heavy"] is False
    assert (
        client.patch(source_url, json={"is_heavy": True}, headers=maintainer_headers).json()[
            "is_heavy"
        ]
        is True
    )
    unchanged = client.patch(source_url, json={"attribution": "Updated credit"})
    assert unchanged.status_code == 200
    assert unchanged.json()["is_heavy"] is True
    assert [source["is_heavy"] for source in client.get(URL).json()] == [False, True]
