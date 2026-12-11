"""Exercise Sentry startup and scrape metrics from the API after real requests and loads."""

import json
import runpy
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
import sentry_sdk
import structlog
from fastapi.testclient import TestClient
from prometheus_client.parser import text_string_to_metric_families
from pydantic import SecretStr
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from sqlalchemy import Engine

from src import app as app_module
from src.app import app
from src.core import config, logging
from src.core.project import PROJECT_VERSION
from tests.conftest import Provider
from tests.test_reference_api import STATES_URL, URL, add_counties
from tests.test_reference_load import add_source
from tests.test_reference_queue import FIRST, SECOND, second_load_waiting


class EventTransport(Transport):
    def __init__(self) -> None:
        super().__init__()
        self.events: list[dict[str, Any]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        if (event := envelope.get_event()) is not None:
            self.events.append(dict(event))


@pytest.mark.parametrize("dsn", [None, "", "https://test@example.invalid/1"])
def test_sentry_startup(dsn: str | None, monkeypatch: pytest.MonkeyPatch) -> None:
    transport = EventTransport()
    init = sentry_sdk.init
    previous_client = sentry_sdk.get_client()
    calls = 0

    def init_with_test_transport(**options: Any) -> Any:
        nonlocal calls
        calls += 1
        return init(**(options | {"transport": transport}))

    monkeypatch.setattr(sentry_sdk, "init", init_with_test_transport)
    monkeypatch.setattr(
        config,
        "settings",
        config.settings.model_copy(update={"sentry_dsn": None if dsn is None else SecretStr(dsn)}),
    )
    # The real app already configured structlog during collection.
    monkeypatch.setattr(logging, "configure_logging", lambda *_args: None)
    try:
        runpy.run_path(str(Path(__file__).resolve().parents[1] / "src" / "app.py"))
        if not dsn:
            assert calls == 0
            return

        assert calls == 1
        log = structlog.get_logger(__name__)
        query_value = "-".join(("private", "service", "query"))
        subprocess.run(
            [sys.executable, "-c", "pass", f"https://example.invalid/service?key={query_value}"],
            check=True,
        )
        log.error("load_failed", layer="boundaries.counties")
        try:
            local_password = "-".join(("sensitive", "local", "value"))
            assert local_password
            raise RuntimeError("test exception")
        except RuntimeError:
            log.exception("load_exception")

        [plain, exception] = transport.events
        assert query_value not in json.dumps(plain)
        assert "load_failed" in str(plain["logentry"])
        assert plain["level"] == "error"
        assert plain["environment"] == config.settings.app_env
        assert plain["release"] == PROJECT_VERSION
        frames = exception["exception"]["values"][0]["stacktrace"]["frames"]
        assert frames
        assert all(not frame.get("vars") for frame in frames)
        assert local_password not in json.dumps(exception)
    finally:
        if calls:
            sentry_sdk.get_client().close()
        sentry_sdk.get_global_scope().set_client(previous_client)


METRICS_HEADERS = {"Authorization": "Bearer test-collector-token"}


@pytest.fixture
def metrics_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        app_module,
        "settings",
        config.settings.model_copy(
            update={"metrics_bearer_token": SecretStr("test-collector-token")}
        ),
    )


class Scrape:
    def __init__(self, client: TestClient) -> None:
        response = client.get("/metrics", headers=METRICS_HEADERS)
        assert response.status_code == 200
        self.samples = [
            sample
            for family in text_string_to_metric_families(response.text)
            for sample in family.samples
        ]

    def value(self, name: str, **labels: str) -> float:
        return sum(
            sample.value
            for sample in self.samples
            if sample.name == name
            and all(sample.labels.get(key) == value for key, value in labels.items())
        )


@pytest.mark.usefixtures("api_engine", "metrics_token")
def test_http_metrics() -> None:
    with TestClient(app) as client:
        assert client.get("/metrics").status_code == 401
        assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
        before = Scrape(client)
        assert client.get(STATES_URL).status_code == 200
        assert client.get("/api/health").status_code == 200
        assert "/metrics" not in client.get("/openapi.json").json()["paths"]
        after = Scrape(client)
        labels = {"handler": STATES_URL, "status": "200"}
        for name in ("http_requests_total", "http_request_duration_seconds_count"):
            assert after.value(name, **labels) - before.value(name, **labels) == 1
        assert all(
            sample.labels.get("handler") not in {"/metrics", "/api/health"}
            for sample in after.samples
        )


@pytest.mark.usefixtures("api_engine")
def test_metrics_disabled_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        app_module, "settings", config.settings.model_copy(update={"metrics_bearer_token": None})
    )
    with TestClient(app) as client:
        assert client.get("/metrics", headers=METRICS_HEADERS).status_code == 404


@pytest.mark.usefixtures("metrics_token")
def test_finished_load_metrics(api_engine: Engine, provider: Provider) -> None:
    add_counties(api_engine, provider)
    add_source(api_engine, layer=FIRST, download_url=f"{provider.url}/missing.zip")
    with TestClient(app) as client:
        before = Scrape(client)
        response = client.post(
            URL, json=[{"layer": layer, "state": "TX"} for layer in ("boundaries.counties", FIRST)]
        )
        assert response.status_code == 202
        after = Scrape(client)
        for layer, status in (("boundaries.counties", "succeeded"), (FIRST, "failed")):
            labels = {"layer": layer, "status": status}
            name = "atlas_loads_finished_total"
            assert after.value(name, **labels) - before.value(name, **labels) == 1


@pytest.mark.usefixtures("metrics_token")
def test_running_queued_and_canceled_load_metrics(
    api_engine: Engine, provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    with TestClient(app) as client:
        before = Scrape(client)
        with second_load_waiting(api_engine, provider, monkeypatch, FIRST):
            during = Scrape(client)
            for name in ("atlas_loads_running", "atlas_loads_queued"):
                assert any(sample.name == name for sample in during.samples)
                assert during.value(name) - before.value(name) == 1
        after = Scrape(client)
        for name in ("atlas_loads_running", "atlas_loads_queued"):
            assert after.value(name) == before.value(name) == 0
        for layer in (FIRST, SECOND):
            labels = {"layer": layer, "status": "canceled"}
            name = "atlas_loads_finished_total"
            assert after.value(name, **labels) - before.value(name, **labels) == 1
