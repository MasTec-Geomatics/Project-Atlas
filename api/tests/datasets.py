"""Small datasets for loading, built and zipped the way providers package their downloads.

Used by the API tests and, through ``tests.web_datasets``, by the web tests, which build
them inside the API's own container. Only the app and the standard library are imported
here, because that container has no test packages.
"""

import json
import zipfile
from pathlib import Path
from typing import Any

from src.reference import load


def square(lon: float, lat: float, size: float = 0.1) -> list[list[float]]:
    """Return a square ring with its lower-left corner at ``lon``, ``lat``."""
    return [[lon, lat], [lon, lat + size], [lon + size, lat + size], [lon + size, lat], [lon, lat]]


# National files hold every state; each load keeps only its own state's rows.
STATES: list[dict[str, Any]] = [
    {"STATEFP": "48", "STUSPS": "TX", "NAME": "Texas", "ring": square(-98.0, 31.0, 1.0)},
    {"STATEFP": "22", "STUSPS": "LA", "NAME": "Louisiana", "ring": square(-92.0, 31.0, 1.0)},
]
COUNTIES: list[dict[str, Any]] = [
    {"STATEFP": "48", "GEOID": "48453", "NAME": "Travis", "ring": square(-97.8, 30.2)},
    {"STATEFP": "48", "GEOID": "48201", "NAME": "Harris", "ring": square(-95.4, 29.7)},
    {
        "STATEFP": "22",
        "GEOID": "22033",
        "NAME": "East Baton Rouge",
        "ring": square(-91.1, 30.4),
    },
]
PLACES: list[dict[str, Any]] = [
    {"GEOID": "4805000", "NAME": "Austin", "ring": square(-97.75, 30.25)},
    {"GEOID": "4835000", "NAME": "Houston", "ring": square(-95.35, 29.75)},
]
WETLANDS: list[dict[str, Any]] = [
    {
        "ATTRIBUTE": "PEM1C",
        "WETLAND_TYPE": "Freshwater Emergent Wetland",
        "ACRES": 2.5,
        "ring": square(-97.5, 31.5),
    },
    {"ATTRIBUTE": "L1UBH", "WETLAND_TYPE": "Lake", "ACRES": 40.0, "ring": square(-97.4, 31.4)},
]


def write_zip(
    directory: Path,
    name: str,
    features: list[dict[str, Any]],
    *,
    gdal_format: str = "ESRI Shapefile",
    layer_name: str | None = None,
    measured: bool = False,
) -> None:
    """Write ``<name>.zip`` holding one dataset, the way providers package downloads.

    The dataset is stored in EPSG:4269 (NAD83), so the staging step has to reproject it.

    Args:
        directory: The test's folder on the provider server.
        name: File name without extension, such as ``tl_2026_us_state``.
        features: Attributes plus a ``ring`` for each polygon.
        gdal_format: ``ESRI Shapefile`` or ``GPKG``.
        layer_name: Layer name inside a GeoPackage.
        measured: Whether each point also has a measure (M) value, as some providers'
            line files do.
    """
    collection = {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "properties": {key: value for key, value in feature.items() if key != "ring"},
                "geometry": {"type": "Polygon", "coordinates": [feature["ring"]]},
            }
            for feature in features
        ],
    }
    build = directory / "build" / name
    build.mkdir(parents=True, exist_ok=True)
    geojson = build / f"{name}.geojson"
    geojson.write_text(json.dumps(collection))
    suffix = ".shp" if gdal_format == "ESRI Shapefile" else ".gpkg"
    layer = [] if layer_name is None else ["-nln", layer_name]
    dimensions = ["-dim", "XYM"] if measured else []
    load.run_gdal(
        "ogr2ogr",
        [
            "-f",
            gdal_format,
            str(build / f"{name}{suffix}"),
            str(geojson),
            "-a_srs",
            "EPSG:4269",
            *layer,
            *dimensions,
        ],
    )

    with zipfile.ZipFile(directory / f"{name}.zip", "w") as archive:
        for part in build.iterdir():
            if part.suffix != ".geojson":
                archive.write(part, part.name)
