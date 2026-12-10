"""Tests for the admin page's load endpoints.

- ``GET /api/v1/reference/states``: the states for the **Add a state** box.
- ``GET /api/v1/reference/layers``: the layers, one column each.
- ``POST /api/v1/reference/loads``: the **Load** button. The request is a list of layer
  and state pairs, one per checked box.
- ``GET /api/v1/reference/loads``: the last load of each layer and state, for the
  progress bar and the result in each box.

The loads the endpoint starts really run: they download from the nginx provider server and
load into the PostGIS test database (tests/conftest.py).
"""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, insert, select, update

from src.app import app
from src.reference.models.public import LoadRun, Source
from tests.conftest import Provider
from tests.datasets import COUNTIES, WETLANDS, write_zip
from tests.logs import find
from tests.test_reference_load import add_source, database_refuses, loaded_table, rows

client = TestClient(app)

URL = "/api/v1/reference/loads"
STATES_URL = "/api/v1/reference/states"
LAYERS_URL = "/api/v1/reference/layers"

# A wetland only Texas's own source has.
TEXAS_WETLANDS = [
    {
        "ATTRIBUTE": "PFO1A",
        "WETLAND_TYPE": "Freshwater Forested/Shrub Wetland",
        "ACRES": 7.0,
        "ring": [[-97.6, 31.6], [-97.6, 31.7], [-97.5, 31.7], [-97.5, 31.6], [-97.6, 31.6]],
    }
]


def add_counties(engine: Engine, provider: Provider) -> None:
    """Serve the national county file and add its source, kept to each load's state."""
    write_zip(provider.folder, "tl_2026_us_county", COUNTIES)
    add_source(
        engine,
        layer="boundaries.counties",
        download_url=f"{provider.url}/tl_2026_us_county.zip",
        keep={"STATEFP": ["{fips}"]},
    )


def load_runs(engine: Engine) -> list[tuple[object, ...]]:
    """The layer, state, and status of every ``public.load_runs`` row."""
    return rows(
        engine,
        select(LoadRun.layer, LoadRun.state, LoadRun.status).order_by(LoadRun.layer, LoadRun.state),
    )


def test_load_pairs(api_engine: Engine, provider: Provider) -> None:
    """Each layer and state pair is loaded, and the response lists them."""
    add_counties(api_engine, provider)

    response = client.post(
        URL,
        json=[
            {"layer": "boundaries.counties", "state": "TX"},
            {"layer": "boundaries.counties", "state": "LA"},
        ],
    )

    assert response.status_code == 202
    assert response.json() == {
        "loads": [
            {"layer": "boundaries.counties", "state": "TX", "federal_only": False},
            {"layer": "boundaries.counties", "state": "LA", "federal_only": False},
        ]
    }
    assert load_runs(api_engine) == [
        ("boundaries.counties", "LA", "succeeded"),
        ("boundaries.counties", "TX", "succeeded"),
    ]
    counties = loaded_table("boundaries.counties", "state", "name")
    assert rows(
        api_engine, select(counties.c.state, counties.c.name).order_by(counties.c.name)
    ) == [
        ("LA", "East Baton Rouge"),
        ("TX", "Harris"),
        ("TX", "Travis"),
    ]


def add_federal_and_texas_wetlands(engine: Engine, provider: Provider) -> None:
    """Serve a federal and a Texas wetlands file, and add a source for each."""
    write_zip(provider.folder, "wetlands_us", WETLANDS)
    write_zip(provider.folder, "wetlands_tx", TEXAS_WETLANDS)
    add_source(engine, layer="hydro.wetlands", download_url=f"{provider.url}/wetlands_us.zip")
    add_source(
        engine,
        layer="hydro.wetlands",
        state="TX",
        download_url=f"{provider.url}/wetlands_tx.zip",
    )


def test_state_source_is_used(api_engine: Engine, provider: Provider) -> None:
    """A state's sources are used for it; other states use the federal source."""
    add_federal_and_texas_wetlands(api_engine, provider)

    client.post(
        URL,
        json=[
            {"layer": "hydro.wetlands", "state": "TX"},
            {"layer": "hydro.wetlands", "state": "LA"},
        ],
    )

    wetlands = loaded_table("hydro.wetlands", "state", "attribute")
    assert rows(
        api_engine,
        select(wetlands.c.state, wetlands.c.attribute).order_by(
            wetlands.c.state, wetlands.c.attribute
        ),
    ) == [("LA", "L1UBH"), ("LA", "PEM1C"), ("TX", "PFO1A")]


def test_federal_only_replaces_state_source_rows(api_engine: Engine, provider: Provider) -> None:
    """A federal-only load ignores the state's source and replaces the rows it loaded."""
    add_federal_and_texas_wetlands(api_engine, provider)
    wetlands = loaded_table("hydro.wetlands", "state", "attribute")
    texas = (
        select(wetlands.c.attribute).where(wetlands.c.state == "TX").order_by(wetlands.c.attribute)
    )
    client.post(URL, json=[{"layer": "hydro.wetlands", "state": "TX"}])
    assert rows(api_engine, texas) == [("PFO1A",)]
    asked = [{"layer": "hydro.wetlands", "state": "TX", "federal_only": True}]

    response = client.post(URL, json=asked)

    assert response.status_code == 202
    assert response.json() == {"loads": asked}
    assert rows(api_engine, texas) == [("L1UBH",), ("PEM1C",)]
    assert len(provider.requests("wetlands_tx.zip")) == 1
    last = max(client.get(URL).json(), key=lambda run: run["id"])
    assert last["federal_only"] is True


def test_federal_only_swap_and_success_commit_together(
    api_engine: Engine, provider: Provider
) -> None:
    """When the success can't be recorded, the state's rows and its last load both stay."""
    add_federal_and_texas_wetlands(api_engine, provider)
    client.post(URL, json=[{"layer": "hydro.wetlands", "state": "TX"}])

    with database_refuses(api_engine, "public.load_runs", "UPDATE", "NEW.status = 'succeeded'"):
        client.post(URL, json=[{"layer": "hydro.wetlands", "state": "TX", "federal_only": True}])

    wetlands = loaded_table("hydro.wetlands", "attribute")
    assert rows(api_engine, select(wetlands.c.attribute)) == [("PFO1A",)]
    runs = select(LoadRun.status, LoadRun.federal_only).order_by(LoadRun.id)
    assert rows(api_engine, runs) == [("succeeded", False), ("failed", True)]


def test_federal_only_needs_an_enabled_federal_source(
    api_engine: Engine, provider: Provider
) -> None:
    """Neither a state source nor a disabled federal one is used, and nothing is started."""
    link = f"{provider.url}/wetlands.zip"
    add_counties(api_engine, provider)
    add_source(api_engine, layer="hydro.wetlands", state="TX", download_url=link)
    add_source(api_engine, layer="hydro.wetlands", download_url=link, is_enabled=False)

    response = client.post(
        URL,
        json=[
            {"layer": "boundaries.counties", "state": "TX", "federal_only": True},
            {"layer": "hydro.wetlands", "state": "TX", "federal_only": True},
        ],
    )

    assert response.status_code == 422
    assert response.json() == {"detail": ["No enabled federal source for hydro.wetlands in TX"]}
    assert load_runs(api_engine) == []


def test_source_edited_during_planning(api_engine: Engine, provider: Provider) -> None:
    """Every state loads from the same link when the source changes partway through planning."""
    write_zip(provider.folder, "wetlands_us", WETLANDS)
    add_source(api_engine, layer="hydro.wetlands", download_url=f"{provider.url}/wetlands_us.zip")
    edits: list[str] = []

    def edit_source(*args: object) -> None:
        """Change the link right after the first state's sources are read."""
        if "FROM public.sources" in str(args[2]) and not edits:
            edits.append("edited")
            with api_engine.begin() as connection:
                connection.execute(update(Source).values(download_url=f"{provider.url}/new.zip"))

    event.listen(api_engine, "after_cursor_execute", edit_source)
    try:
        client.post(
            URL,
            json=[
                {"layer": "hydro.wetlands", "state": state, "federal_only": True}
                for state in ("LA", "TX")
            ],
        )
    finally:
        event.remove(api_engine, "after_cursor_execute", edit_source)

    assert edits == ["edited"]
    assert load_runs(api_engine) == [
        ("hydro.wetlands", "LA", "succeeded"),
        ("hydro.wetlands", "TX", "succeeded"),
    ]
    assert provider.requests("new.zip") == []


def test_pair_with_and_without_federal_only(api_engine: Engine, provider: Provider) -> None:
    """A pair asked for both ways answers 422, instead of picking one, and starts nothing."""
    add_counties(api_engine, provider)

    response = client.post(
        URL,
        json=[
            {"layer": "boundaries.counties", "state": "TX"},
            {"layer": "boundaries.counties", "state": "TX", "federal_only": True},
        ],
    )

    assert response.status_code == 422
    assert response.json() == {
        "detail": ["boundaries.counties in TX is asked for both with and without federal_only"]
    }
    assert load_runs(api_engine) == []


def test_duplicate_pairs_load_once(api_engine: Engine, provider: Provider) -> None:
    """The same layer and state sent twice is loaded once."""
    add_counties(api_engine, provider)

    response = client.post(
        URL,
        json=[
            {"layer": "boundaries.counties", "state": "TX"},
            {"layer": "boundaries.counties", "state": "TX"},
        ],
    )

    assert response.json() == {
        "loads": [{"layer": "boundaries.counties", "state": "TX", "federal_only": False}]
    }
    assert load_runs(api_engine) == [("boundaries.counties", "TX", "succeeded")]
    assert len(provider.requests("tl_2026_us_county.zip")) == 1


def test_problems_start_nothing(api_engine: Engine, provider: Provider) -> None:
    """An unknown layer or a missing source answers 422, listing each, and starts nothing."""
    add_counties(api_engine, provider)

    response = client.post(
        URL,
        json=[
            {"layer": "boundaries.counties", "state": "TX"},
            {"layer": "Not a layer", "state": "TX"},
            {"layer": "boundaries.places", "state": "LA"},
        ],
    )

    assert response.status_code == 422
    assert response.json() == {
        "detail": [
            "No layer named 'Not a layer'",
            "No enabled source for boundaries.places in LA",
        ]
    }
    assert load_runs(api_engine) == []


def test_batch_with_invalid_source_url_identifies_the_pair(api_engine: Engine) -> None:
    add_source(
        api_engine,
        layer="hydro.wetlands",
        download_url="https://example.com:invalid/features.zip?token=private",
    )
    add_source(api_engine, layer="boundaries.counties", download_url="https://example.com/a.zip")

    response = client.post(
        URL,
        json=[
            {"layer": "hydro.wetlands", "state": "TX"},
            {"layer": "boundaries.counties", "state": "LA"},
        ],
    )

    assert response.status_code == 422
    assert response.json() == {
        "detail": ["hydro.wetlands in TX: The provider URL is invalid. Check the source link."]
    }
    assert load_runs(api_engine) == []


def test_empty_request(api_engine: Engine) -> None:
    """A request with no pairs answers 422 and starts nothing."""
    response = client.post(URL, json=[])

    assert response.status_code == 422
    assert load_runs(api_engine) == []


def test_bad_state_code(api_engine: Engine) -> None:
    """The state must be a two-letter uppercase code."""
    response = client.post(URL, json=[{"layer": "boundaries.counties", "state": "tx"}])

    assert response.status_code == 422
    assert load_runs(api_engine) == []


def test_failed_load_does_not_break_the_response(api_engine: Engine, provider: Provider) -> None:
    """A load that fails in the background still leaves the 202 response intact."""
    add_source(api_engine, layer="hydro.wetlands", download_url=f"{provider.url}/missing.zip")

    response = client.post(URL, json=[{"layer": "hydro.wetlands", "state": "TX"}])

    assert response.status_code == 202
    assert load_runs(api_engine) == [("hydro.wetlands", "TX", "failed")]


def test_failed_background_loads_are_listed(
    api_engine: Engine, provider: Provider, caplog: pytest.LogCaptureFixture
) -> None:
    """The background warning names only the loads that failed, and how many there were."""
    add_source(api_engine, layer="hydro.wetlands", download_url=f"{provider.url}/missing.zip")
    add_counties(api_engine, provider)

    client.post(
        URL,
        json=[
            {"layer": "hydro.wetlands", "state": "TX"},
            {"layer": "boundaries.counties", "state": "TX"},
        ],
    )

    warning = find(caplog, "background_load_failed")
    assert (warning["failed"], warning["total"]) == (["hydro.wetlands:TX"], 2)
    assert "loads" not in warning


def add_run(engine: Engine, layer: str, state: str, status: str, started: datetime) -> None:
    """Insert one ``public.load_runs`` row."""
    finished = None if status == "running" else started
    with engine.begin() as connection:
        connection.execute(
            insert(LoadRun).values(
                layer=layer,
                state=state,
                status=status,
                rows_loaded=10 if status == "succeeded" else None,
                error="source is down" if status == "failed" else None,
                started_at=started,
                finished_at=finished,
            )
        )


def test_states_have_code_and_name() -> None:
    """Every state comes back with its code and full name, so either can be searched."""
    response = client.get(STATES_URL)

    assert response.status_code == 200
    states = response.json()
    assert len(states) == 51
    assert {"code": "NC", "name": "North Carolina"} in states
    assert {"code": "DC", "name": "District of Columbia"} in states


def test_states_are_in_name_order() -> None:
    """States come back alphabetized by full name."""
    names = [state["name"] for state in client.get(STATES_URL).json()]

    assert names == sorted(names)


def test_layers_come_from_the_sources(api_engine: Engine, provider: Provider) -> None:
    """Every layer with a source comes back once, by name, grouped by its schema."""
    link = f"{provider.url}/data.zip"
    add_source(api_engine, layer="hydro.wetlands", download_url=link)
    add_source(api_engine, layer="hydro.wetlands", state="TX", download_url=link)
    add_source(api_engine, layer="energy.pipelines", state="TX", download_url=link)

    response = client.get(LAYERS_URL)

    assert response.status_code == 200
    assert response.json() == [
        {
            "name": "energy.pipelines",
            "title": "pipelines",
            "group": "energy",
            "has_federal_source": False,
        },
        {
            "name": "hydro.wetlands",
            "title": "wetlands",
            "group": "hydro",
            "has_federal_source": True,
        },
    ]


def test_disabled_federal_source_does_not_count(api_engine: Engine, provider: Provider) -> None:
    """A layer whose only federal source is disabled is listed without a federal source."""
    link = f"{provider.url}/data.zip"
    add_source(api_engine, layer="hydro.wetlands", download_url=link, is_enabled=False)
    add_source(api_engine, layer="hydro.wetlands", state="TX", download_url=link)

    [layer] = client.get(LAYERS_URL).json()

    assert layer["has_federal_source"] is False


@pytest.mark.usefixtures("api_engine")
def test_no_layers_without_sources() -> None:
    """With no sources, there are no layers."""
    assert client.get(LAYERS_URL).json() == []


def test_last_load_of_each_layer_and_state(api_engine: Engine) -> None:
    """Only the newest load of each layer and state comes back."""
    add_run(api_engine, "hydro.wetlands", "TX", "failed", datetime(2026, 11, 1, tzinfo=UTC))
    add_run(api_engine, "hydro.wetlands", "TX", "succeeded", datetime(2026, 11, 2, tzinfo=UTC))
    add_run(api_engine, "boundaries.counties", "LA", "running", datetime(2026, 11, 3, tzinfo=UTC))

    response = client.get(URL)

    assert response.status_code == 200
    loads = {(item["layer"], item["state"]): item for item in response.json()}
    assert set(loads) == {("hydro.wetlands", "TX"), ("boundaries.counties", "LA")}
    assert loads["hydro.wetlands", "TX"]["status"] == "succeeded"
    assert loads["hydro.wetlands", "TX"]["rows_loaded"] == 10
    assert loads["boundaries.counties", "LA"]["status"] == "running"
    assert loads["boundaries.counties", "LA"]["finished_at"] is None


def test_last_load_of_each_mode(api_engine: Engine) -> None:
    """A later load from the state's own source doesn't hide how the federal-only one ended."""
    with api_engine.begin() as connection:
        for federal_only, status in ((True, "succeeded"), (True, "failed"), (False, "succeeded")):
            connection.execute(
                insert(LoadRun).values(
                    layer="hydro.wetlands", state="TX", federal_only=federal_only, status=status
                )
            )

    loads = client.get(URL).json()

    assert [(run["federal_only"], run["status"]) for run in loads] == [
        (False, "succeeded"),
        (True, "failed"),
    ]


def test_failed_load_has_its_error(api_engine: Engine) -> None:
    """A failed load comes back with its error, so the page can show why."""
    add_run(api_engine, "hydro.wetlands", "TX", "failed", datetime(2026, 11, 1, tzinfo=UTC))

    [load] = client.get(URL).json()

    assert load["status"] == "failed"
    assert load["error"] == "source is down"


def test_no_loads_yet(api_engine: Engine) -> None:
    """With nothing loaded, the list is empty."""
    assert client.get(URL).json() == []


def test_running_load_shows_its_stage(api_engine: Engine) -> None:
    """A running load comes back with its stage and how far along that stage is."""
    with api_engine.begin() as connection:
        connection.execute(
            insert(LoadRun).values(
                layer="hydro.wetlands",
                state="TX",
                status="running",
                stage="unzipping",
                progress_done=340,
                progress_total=1200,
            )
        )

    [load] = client.get(URL).json()

    assert (load["stage"], load["progress_done"], load["progress_total"]) == (
        "unzipping",
        340,
        1200,
    )


def test_startup_fails_interrupted_loads(api_engine: Engine) -> None:
    """When the API starts, loads it left running are recorded as failed."""
    add_run(api_engine, "hydro.wetlands", "TX", "running", datetime(2026, 11, 1, tzinfo=UTC))

    with TestClient(app):
        [load] = client.get(URL).json()

    assert (load["status"], load["error"]) == ("failed", "The API restarted during this load.")
