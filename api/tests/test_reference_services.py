"""Regression tests for GDAL service responses."""

import json
from pathlib import Path

import pytest

from src.reference.load import LoadError, run_gdal
from tests.conftest import REQUEST_PATH, Provider


def test_arcgis_error_on_later_page_fails_translation(provider: Provider, tmp_path: Path) -> None:
    """An HTTP 200 ArcGIS error after the first page fails the entire GDAL translation."""
    page_one = {
        "objectIdFieldName": "OBJECTID",
        "geometryType": "esriGeometryPoint",
        "spatialReference": {"wkid": 4326},
        "fields": [{"name": "OBJECTID", "type": "esriFieldTypeOID", "alias": "OBJECTID"}],
        "features": [{"attributes": {"OBJECTID": 1}, "geometry": {"x": -97, "y": 30}}],
        "exceededTransferLimit": True,
    }
    page_two = {"error": {"code": 500, "message": "Error performing query operation"}}
    (provider.folder / "page-1.json").write_text(json.dumps(page_one))
    (provider.folder / "page-2.json").write_text(json.dumps(page_two))
    url = (
        f"{provider.server.base_url}/arcgis/{provider.name}/query"
        "?where=1%3D1&outFields=*&f=json&orderByFields=OBJECTID&resultRecordCount=1"
    )

    with pytest.raises(LoadError) as failure:
        run_gdal("ogr2ogr", ["-f", "GPKG", str(tmp_path / "copy.gpkg"), f"ESRIJSON:{url}"])

    assert failure.value.category == "invalid_source_response"
    stdout, _ = provider.server.container.get_logs()
    assert any(
        request.startswith(f"/arcgis/{provider.name}/query?") and "resultOffset=1" in request
        for request in REQUEST_PATH.findall(stdout.decode())
    )
