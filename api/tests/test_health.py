"""Tests for application health and database startup recovery."""

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine
from sqlalchemy.exc import OperationalError

from src import app as app_module
from src.app import app
from src.core.project import PROJECT_NAME, PROJECT_VERSION
from tests.logs import find

client = TestClient(app)


def test_health_check() -> None:
    """Test the health check endpoint"""
    response = client.get("/api/health")

    assert response.status_code == 200
    assert response.json() == {
        "status": "OK",
        "name": PROJECT_NAME,
        "version": PROJECT_VERSION,
    }


def test_startup_database_disconnect_is_reported_safely(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """The API starts and reports the failed run reconciliation without connection details."""
    private_host = "internal-database.example.test"

    def fail_interrupted_runs(engine: Engine) -> int:
        raise OperationalError(
            None,
            None,
            Exception(f"Connection error at {private_host}"),
            connection_invalidated=True,
        )

    monkeypatch.setattr(app_module, "fail_interrupted_runs", fail_interrupted_runs)

    with TestClient(app) as started:
        assert started.get("/api/health").status_code == 200

    failure = find(caplog, "interrupted_loads_not_checked")
    assert failure["error_category"] == "database_connectivity_failure"
    assert private_host not in caplog.text
