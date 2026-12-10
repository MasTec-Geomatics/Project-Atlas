"""Tests for loading from GoAnywhere share pages, such as the RRC's county downloads.

The share server (tests/share_server.py) runs in its own container and answers like a
GoAnywhere share: it lists its files the way GoAnywhere does, checks the session cookie and
token on every request, and answers a row click with the file. So the full open, list,
download, stage, and swap steps run against a real web server and a real PostGIS
database, without the internet.
"""

import io
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, select

from src.reference import load
from src.reference.load import LoadError, check_link, plan_loads, run_loads
from src.reference.models.public import LoadRun, SourceCheck
from tests.conftest import Provider, Share
from tests.test_reference_load import add_source, kept_downloads, loaded_table, rows

# Wells with an API number, one per county file.
WELLS: dict[str, list[dict[str, Any]]] = {
    "001": [{"API": "00130001", "point": [-95.6, 31.8]}],
    "003": [{"API": "00330001", "point": [-102.6, 32.3]}],
}

# Well bottoms, one per county file.
BOTTOMS: dict[str, list[dict[str, Any]]] = {
    "001": [{"API": "00130001", "point": [-95.61, 31.81]}],
    "003": [{"API": "00330001", "point": [-102.61, 32.31]}],
}


def county_zip(work_dir: Path, layers: dict[str, list[dict[str, Any]]]) -> bytes:
    """Build a county zip holding one shapefile per layer, the way the RRC packages them.

    Args:
        work_dir: Folder to build the shapefiles in.
        layers: Each shapefile name, such as ``well001s``, to its points.

    Returns:
        The zip's bytes.
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, features in layers.items():
            build = work_dir / name
            build.mkdir(parents=True)
            geojson = build / f"{name}.geojson"
            geojson.write_text(
                json.dumps(
                    {
                        "type": "FeatureCollection",
                        "features": [
                            {
                                "type": "Feature",
                                "properties": {
                                    key: value for key, value in item.items() if key != "point"
                                },
                                "geometry": {"type": "Point", "coordinates": item["point"]},
                            }
                            for item in features
                        ],
                    }
                )
            )
            load.run_gdal(
                "ogr2ogr",
                ["-f", "ESRI Shapefile", str(build / f"{name}.shp"), str(geojson)],
            )
            for part in build.iterdir():
                if part.suffix != ".geojson":
                    archive.write(part, part.name)
    return buffer.getvalue()


def add_share_source(engine: Engine, share: Share, layer: str, source_layer: str) -> None:
    """Insert an RRC-style well source that reads ``well{county}.zip`` from the share."""
    add_source(
        engine,
        layer=layer,
        state="TX",
        access_type="share",
        download_url=share.url,
        file_name="well{county}.zip",
        source_layer=source_layer,
    )


def add_well_files(share: Share, work_dir: Path) -> None:
    """Put a well file for counties 001 and 003 in the share, plus a file that doesn't match."""
    for county in ("001", "003"):
        (share.folder / f"well{county}.zip").write_bytes(
            county_zip(
                work_dir / county,
                {f"well{county}s": WELLS[county], f"well{county}b": BOTTOMS[county]},
            )
        )
    (share.folder / "pipeline001.zip").write_bytes(b"not a well file")


def test_share_load_reads_every_county(clean_engine: Engine, share: Share, tmp_path: Path) -> None:
    """A share source loads its layer from every county file, past the page's first row."""
    add_well_files(share, tmp_path)
    add_share_source(clean_engine, share, "energy.oilgas_wells", "well{county}s")

    run_loads(clean_engine, [plan_loads(clean_engine, "energy.oilgas_wells", "TX")])

    wells = loaded_table("energy.oilgas_wells_tx", "state", "api")
    assert rows(clean_engine, select(*wells.c["state", "api"]).order_by(wells.c.api)) == [
        ("TX", "00130001"),
        ("TX", "00330001"),
    ]
    assert share.downloads() == ["well001.zip", "well003.zip"]
    assert kept_downloads() == []


def test_unchanged_file_beside_a_share_is_not_an_update(
    clean_engine: Engine, provider: Provider, share: Share, tmp_path: Path
) -> None:
    """A share has no version, so it doesn't make its layer's unchanged file look updated."""
    add_well_files(share, tmp_path)
    add_share_source(clean_engine, share, "energy.oilgas_wells", "well{county}s")
    wells = county_zip(tmp_path / "file", {"wells": WELLS["001"]})
    (provider.folder / "wells.zip").write_bytes(wells)
    add_source(
        clean_engine,
        layer="energy.oilgas_wells",
        state="TX",
        download_url=f"{provider.url}/wells.zip",
    )
    run_loads(clean_engine, [plan_loads(clean_engine, "energy.oilgas_wells", "TX")])

    assert load.check_sources(clean_engine) == 1

    checks = select(SourceCheck.update_available, SourceCheck.error)
    assert rows(clean_engine, checks) == [(False, None)]


def test_county_without_the_layer_is_skipped(
    clean_engine: Engine, share: Share, tmp_path: Path
) -> None:
    """A county file that doesn't hold the layer is skipped, and the rest still load."""
    (share.folder / "well001.zip").write_bytes(
        county_zip(tmp_path / "001", {"well001s": WELLS["001"]})
    )
    (share.folder / "well507.zip").write_bytes(
        county_zip(tmp_path / "507", {"well507b": BOTTOMS["001"]})
    )
    add_share_source(clean_engine, share, "energy.oilgas_wells", "well{county}s")

    run_loads(clean_engine, [plan_loads(clean_engine, "energy.oilgas_wells", "TX")])

    wells = loaded_table("energy.oilgas_wells", "api")
    assert rows(clean_engine, select(wells.c.api)) == [("00130001",)]


def test_layers_sharing_a_file_download_it_once(
    clean_engine: Engine, share: Share, tmp_path: Path
) -> None:
    """Layers read from the same county files download each file once."""
    add_well_files(share, tmp_path)
    add_share_source(clean_engine, share, "energy.oilgas_wells", "well{county}s")
    add_share_source(clean_engine, share, "energy.oilgas_well_bottoms", "well{county}b")

    run_loads(
        clean_engine,
        [
            plan_loads(clean_engine, "energy.oilgas_wells", "TX"),
            plan_loads(clean_engine, "energy.oilgas_well_bottoms", "TX"),
        ],
    )

    assert share.downloads() == ["well001.zip", "well003.zip"]
    bottoms = loaded_table("energy.oilgas_well_bottoms", "api")
    assert rows(clean_engine, select(bottoms.c.api).order_by(bottoms.c.api)) == [
        ("00130001",),
        ("00330001",),
    ]
    assert kept_downloads() == []


def test_share_with_no_matching_file_fails_the_load(
    clean_engine: Engine, share: Share, tmp_path: Path
) -> None:
    """A share with no file matching the file name fails the load."""
    add_well_files(share, tmp_path)
    add_source(
        clean_engine,
        layer="energy.rrc_survey",
        state="TX",
        access_type="share",
        download_url=share.url,
        file_name="surv{county}.zip",
        source_layer="surv{county}p",
    )

    with pytest.raises(LoadError, match=r"No file in the share matches surv\{county\}\.zip"):
        run_loads(clean_engine, [plan_loads(clean_engine, "energy.rrc_survey", "TX")])

    assert rows(clean_engine, select(LoadRun.state, LoadRun.status)) == [
        ("TX", "failed"),
    ]


def test_page_that_is_not_a_share_fails_the_load(clean_engine: Engine, share: Share) -> None:
    """A share link to a page that isn't a share page fails the load."""
    add_source(
        clean_engine,
        layer="energy.oilgas_wells",
        state="TX",
        access_type="share",
        download_url=share.other_page_url,
        file_name="well{county}.zip",
        source_layer="well{county}s",
    )

    with pytest.raises(LoadError, match="is not a share page"):
        run_loads(clean_engine, [plan_loads(clean_engine, "energy.oilgas_wells", "TX")])


def test_check_link_on_a_share_lists_the_first_file(share: Share, tmp_path: Path) -> None:
    """Checking a share link reports the layers and fields of its first matching file."""
    add_well_files(share, tmp_path)

    checked = check_link(
        "energy.oilgas_wells",
        "TX",
        share.url,
        "share",
        "ESRI Shapefile",
        file_name="well{county}.zip",
    )

    assert checked.format == "ESRI Shapefile"
    assert sorted((item.name, item.fields) for item in checked.layers) == [
        ("well001b", ["API"]),
        ("well001s", ["API"]),
    ]
    assert share.downloads() == ["well001.zip"]


def test_check_link_on_a_share_needs_a_file_name(share: Share) -> None:
    """Checking a share link without a file name says what's missing."""

    with pytest.raises(LoadError, match="needs a file name"):
        check_link("energy.oilgas_wells", "TX", share.url, "share", "ESRI Shapefile")


def test_extensionless_share_archive_is_accepted_by_check_and_load(
    clean_engine: Engine, share: Share, tmp_path: Path
) -> None:
    name = "wells001"
    (share.folder / name).write_bytes(county_zip(tmp_path, {"well001s": WELLS["001"]}))
    add_source(
        clean_engine,
        layer="energy.oilgas_wells",
        state="TX",
        access_type="share",
        download_url=share.url,
        file_name=name,
        source_layer="well001s",
    )

    checked = check_link(
        "energy.oilgas_wells", "TX", share.url, "share", "ESRI Shapefile", file_name=name
    )
    assert [layer.name for layer in checked.layers] == ["well001s"]
    run_loads(clean_engine, [plan_loads(clean_engine, "energy.oilgas_wells", "TX")])
    assert rows(clean_engine, select(LoadRun.status)) == [("succeeded",)]
    assert share.downloads() == [name]


def test_extensionless_non_zip_share_is_rejected_before_caching(share: Share) -> None:
    name = "wells001"
    (share.folder / name).write_text("not an archive")
    kept = load.kept_download(load.share_key(share.url, name))
    kept.parent.mkdir(parents=True, exist_ok=True)
    kept.write_text("invalid cached body")

    with pytest.raises(LoadError, match="valid ZIP"):
        check_link(
            "energy.oilgas_wells", "TX", share.url, "share", "ESRI Shapefile", file_name=name
        )
    assert not kept.exists()
    assert not kept.with_suffix(".part").exists()
