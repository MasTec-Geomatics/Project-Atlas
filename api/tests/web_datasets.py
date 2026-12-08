"""Build the datasets the web tests load and check (web/src/test/globalSetup.ts).

The web tests run this inside the API's container, as
``python -m tests.web_datasets <provider folder> <share folder>``. The files are built the
same way the API tests build theirs, with GDAL:

- ``tl_2026_us_state.zip`` and ``wetlands.zip``: the state outlines and wetlands.
- ``places.zip``: a GeoPackage with two layers, ``places`` and ``places_points``.
- ``rrc/pipeline001.zip`` in the share folder: one county's pipelines, as the RRC's share
  holds them.
"""

import json
import sys
import zipfile
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from src.reference import load
from tests.datasets import PLACES, STATES, WETLANDS, write_zip


def geojson(path: Path, features: list[dict[str, Any]], geometry: str) -> Path:
    """Write features to a GeoJSON file, each with its ``ring`` (polygon) or ``point``."""
    collection = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {
                    key: value for key, value in item.items() if key not in ("ring", "point")
                },
                "geometry": (
                    {"type": "Polygon", "coordinates": [item["ring"]]}
                    if geometry == "Polygon"
                    else {"type": "Point", "coordinates": item["point"]}
                ),
            }
            for item in features
        ],
    }
    path.write_text(json.dumps(collection))
    return path


def write_places(folder: Path, work_dir: Path) -> None:
    """Write ``places.zip``: a GeoPackage holding a polygon layer and a point layer."""
    gpkg = work_dir / "places.gpkg"
    polygons = geojson(work_dir / "places.geojson", PLACES, "Polygon")
    points = geojson(
        work_dir / "places_points.geojson",
        [{"NAME": "Austin", "FID_CODE": 1, "point": [-97.74, 30.27]}],
        "Point",
    )
    load.run_gdal("ogr2ogr", ["-f", "GPKG", str(gpkg), str(polygons), "-nln", "places"])
    load.run_gdal("ogr2ogr", ["-update", str(gpkg), str(points), "-nln", "places_points"])
    with zipfile.ZipFile(folder / "places.zip", "w", zipfile.ZIP_DEFLATED) as archive:
        archive.write(gpkg, gpkg.name)


def write_pipelines(share_folder: Path, work_dir: Path) -> None:
    """Write the RRC-style share ``rrc`` with one county's pipeline file."""
    share = share_folder / "rrc"
    share.mkdir()
    share.chmod(0o755)
    lines = geojson(
        work_dir / "pipe001l.geojson",
        [{"SYSTEM_NO": "001", "COMMODITY": "GAS", "point": [-95.6, 31.8]}],
        "Point",
    )
    load.run_gdal("ogr2ogr", ["-f", "ESRI Shapefile", str(work_dir / "pipe001l.shp"), str(lines)])
    with zipfile.ZipFile(share / "pipeline001.zip", "w") as archive:
        for part in work_dir.glob("pipe001l.*"):
            if part.suffix != ".geojson":
                archive.write(part, part.name)


def main(provider_folder: Path, share_folder: Path) -> None:
    """Write every web test dataset into the provider and share folders."""
    write_zip(provider_folder, "tl_2026_us_state", STATES)
    write_zip(provider_folder, "wetlands", WETLANDS)
    with TemporaryDirectory() as places_dir, TemporaryDirectory() as pipelines_dir:
        write_places(provider_folder, Path(places_dir))
        write_pipelines(share_folder, Path(pipelines_dir))


if __name__ == "__main__":
    main(Path(sys.argv[1]), Path(sys.argv[2]))
