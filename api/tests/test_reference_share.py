"""Tests for loading from GoAnywhere share pages, such as the RRC's county downloads.

A local server stands in for the share: it lists its files the way GoAnywhere does,
checks the session cookie and token on every request, and answers a row click with the
file, so the full open, list, download, stage, and swap steps run without the internet.
"""

import io
import json
import re
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs
from wsgiref.simple_server import make_server
from wsgiref.types import StartResponse, WSGIApplication, WSGIEnvironment

import pytest
from sqlalchemy import Engine, select

from src.reference import load
from src.reference.load import LoadError, check_link, plan_loads, run_loads
from src.reference.models.public import LoadRun
from src.reference.share import ROWS_PER_PAGE, VIEW_STATE
from tests.test_reference_load import add_source, kept_downloads, loaded_table, rows, serve

# The share page's address on the fake server.
SHARE_PATH = "/link/share"

# Where the share page's form is sent.
SUBMIT_PATH = "/link/godrivesubmit"

# The session cookie the fake server hands out and expects back.
SESSION = "JSESSIONID=fake-session"

# The page's session token, and the token after every file is listed.
PAGE_VIEW_STATE = "page-view-state"
LIST_VIEW_STATE = "list-view-state"

# The click on a file's row, as the form sends it.
ROW_CLICK = re.compile(r"^fileTable:(\d+):j_id_2f$")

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


@dataclass
class FakeShare:
    """The files a fake share holds, and the files asked for.

    Attributes:
        files: Each file name to its bytes, in the order the share lists them.
        downloads: The name of each file downloaded, in order.
    """

    files: dict[str, bytes] = field(default_factory=dict)
    downloads: list[str] = field(default_factory=list)


def file_rows(names: list[str]) -> str:
    """Return the table rows a share page shows for its files."""
    return "".join(
        f'<tr><td><a href="#" onclick="myfaces.oam.submitForm('
        f"'fileList','fileTable:{index}:j_id_2f');return false;\">{escape(name)}</a></td></tr>"
        for index, name in enumerate(names)
    )


def share_page(names: list[str]) -> str:
    """Return a share page that shows only its first file, like a first page of rows."""
    return (
        "<html><body>"
        f'<form id="fileList" name="fileList" method="post" action="{SUBMIT_PATH}">'
        f"<table>{file_rows(names[:1])}</table>"
        '<input type="hidden" name="javax.faces.ViewState" '
        f'id="j_id__v_0:javax.faces.ViewState:1" value="{PAGE_VIEW_STATE}" />'
        "</form></body></html>"
    )


def every_row_answer(names: list[str]) -> str:
    """Return the answer to the request for every row: the table, then the new token."""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<partial-response id="j_id__v_0"><changes>'
        f'<update id="fileTable"><![CDATA[<table>{file_rows(names)}</table>]]></update>'
        '<update id="j_id__v_0:javax.faces.ViewState:1">'
        f"<![CDATA[{LIST_VIEW_STATE}]]></update>"
        "</changes></partial-response>"
    )


def form_values(environ: WSGIEnvironment) -> dict[str, str]:
    """Read a request's form fields."""
    length = int(environ.get("CONTENT_LENGTH") or "0")
    body = environ["wsgi.input"].read(length).decode()
    return {key: values[0] for key, values in parse_qs(body, keep_blank_values=True).items()}


# A fake share's answer: its HTTP status, body, and content type.
Reply = tuple[str, bytes, str]


def page_reply(share: FakeShare, path: str) -> Reply:
    """Answer a page request: the share page, or a page that isn't a share."""
    if path == SHARE_PATH:
        return "200 OK", share_page(list(share.files)).encode(), "text/html"
    return "200 OK", b"<html><body>Not a share</body></html>", "text/html"


def listing_reply(share: FakeShare, form: dict[str, str]) -> Reply:
    """Answer the request for every row, if it sends the page's token and the row count."""
    if form.get(VIEW_STATE) != PAGE_VIEW_STATE or form.get("fileTable_rows") != ROWS_PER_PAGE:
        return "400 Bad Request", b"Bad listing request", "text/plain"
    return "200 OK", every_row_answer(list(share.files)).encode(), "text/xml"


def clicked_rows(form: dict[str, str]) -> list[int]:
    """Return the row numbers clicked in a form, such as ``12`` for ``fileTable:12:j_id_2f``."""
    clicked: list[int] = []
    for key in form:
        found = ROW_CLICK.match(key)
        if found is not None:
            clicked.append(int(found.group(1)))
    return clicked


def download_reply(share: FakeShare, form: dict[str, str]) -> Reply:
    """Answer a row click with its file, if it sends the listing's token and one row."""
    clicked = clicked_rows(form)
    if form.get(VIEW_STATE) != LIST_VIEW_STATE or len(clicked) != 1:
        return "400 Bad Request", b"Bad download request", "text/plain"
    name = list(share.files)[clicked[0]]
    share.downloads.append(name)
    return "200 OK", share.files[name], "application/force-download"


def share_app(share: FakeShare) -> WSGIApplication:
    """Return a web app that answers like a GoAnywhere share page.

    A page request hands out the session cookie. Every form sent back needs it.
    """

    def app(environ: WSGIEnvironment, start_response: StartResponse) -> list[bytes]:
        is_page = environ["REQUEST_METHOD"] == "GET"
        if is_page:
            status, body, content_type = page_reply(share, environ["PATH_INFO"])
        elif environ["PATH_INFO"] != SUBMIT_PATH or environ.get("HTTP_COOKIE") != SESSION:
            status, body, content_type = "403 Forbidden", b"No session", "text/plain"
        elif environ.get("HTTP_FACES_REQUEST") == "partial/ajax":
            status, body, content_type = listing_reply(share, form_values(environ))
        else:
            status, body, content_type = download_reply(share, form_values(environ))
        headers = [("Content-Type", content_type), ("Content-Length", str(len(body)))]
        if is_page:
            headers.append(("Set-Cookie", f"{SESSION}; Path=/"))
        start_response(status, headers)
        return [body]

    return app


@pytest.fixture
def share_server(clean_engine: Engine) -> Iterator[tuple[FakeShare, str]]:
    """Serve a fake share page, with no layer tables.

    Yields:
        The share, for adding files and reading the downloads, and its base URL.
    """
    share = FakeShare()
    with serve(clean_engine, make_server("127.0.0.1", 0, share_app(share))) as base_url:
        yield share, base_url


def add_share_source(engine: Engine, base_url: str, layer: str, source_layer: str) -> None:
    """Insert an RRC-style well source that reads ``well{county}.zip`` from the share."""
    add_source(
        engine,
        layer=layer,
        state="TX",
        access_type="share",
        download_url=f"{base_url}{SHARE_PATH}",
        file_name="well{county}.zip",
        source_layer=source_layer,
    )


def add_well_files(share: FakeShare, work_dir: Path) -> None:
    """Put a well file for counties 001 and 003 in the share, plus a file that doesn't match."""
    for county in ("001", "003"):
        share.files[f"well{county}.zip"] = county_zip(
            work_dir / county,
            {f"well{county}s": WELLS[county], f"well{county}b": BOTTOMS[county]},
        )
    share.files["pipeline001.zip"] = b"not a well file"


def test_share_load_reads_every_county(
    clean_engine: Engine, share_server: tuple[FakeShare, str], tmp_path: Path
) -> None:
    """A share source loads its layer from every county file, past the page's first row."""
    share, base_url = share_server
    add_well_files(share, tmp_path)
    add_share_source(clean_engine, base_url, "energy.oilgas_wells", "well{county}s")

    run_loads(clean_engine, [plan_loads(clean_engine, "energy.oilgas_wells", "TX")])

    wells = loaded_table("energy.oilgas_wells_tx", "state", "api")
    assert rows(clean_engine, select(*wells.c["state", "api"]).order_by(wells.c.api)) == [
        ("TX", "00130001"),
        ("TX", "00330001"),
    ]
    assert share.downloads == ["well001.zip", "well003.zip"]
    assert kept_downloads() == []


def test_county_without_the_layer_is_skipped(
    clean_engine: Engine, share_server: tuple[FakeShare, str], tmp_path: Path
) -> None:
    """A county file that doesn't hold the layer is skipped, and the rest still load."""
    share, base_url = share_server
    share.files["well001.zip"] = county_zip(tmp_path / "001", {"well001s": WELLS["001"]})
    share.files["well507.zip"] = county_zip(tmp_path / "507", {"well507b": BOTTOMS["001"]})
    add_share_source(clean_engine, base_url, "energy.oilgas_wells", "well{county}s")

    run_loads(clean_engine, [plan_loads(clean_engine, "energy.oilgas_wells", "TX")])

    wells = loaded_table("energy.oilgas_wells", "api")
    assert rows(clean_engine, select(wells.c.api)) == [("00130001",)]


def test_layers_sharing_a_file_download_it_once(
    clean_engine: Engine, share_server: tuple[FakeShare, str], tmp_path: Path
) -> None:
    """Layers read from the same county files download each file once."""
    share, base_url = share_server
    add_well_files(share, tmp_path)
    add_share_source(clean_engine, base_url, "energy.oilgas_wells", "well{county}s")
    add_share_source(clean_engine, base_url, "energy.oilgas_well_bottoms", "well{county}b")

    run_loads(
        clean_engine,
        [
            plan_loads(clean_engine, "energy.oilgas_wells", "TX"),
            plan_loads(clean_engine, "energy.oilgas_well_bottoms", "TX"),
        ],
    )

    assert share.downloads == ["well001.zip", "well003.zip"]
    bottoms = loaded_table("energy.oilgas_well_bottoms", "api")
    assert rows(clean_engine, select(bottoms.c.api).order_by(bottoms.c.api)) == [
        ("00130001",),
        ("00330001",),
    ]
    assert kept_downloads() == []


def test_share_with_no_matching_file_fails_the_load(
    clean_engine: Engine, share_server: tuple[FakeShare, str], tmp_path: Path
) -> None:
    """A share with no file matching the file name fails the load."""
    share, base_url = share_server
    add_well_files(share, tmp_path)
    add_source(
        clean_engine,
        layer="energy.rrc_survey",
        state="TX",
        access_type="share",
        download_url=f"{base_url}{SHARE_PATH}",
        file_name="surv{county}.zip",
        source_layer="surv{county}p",
    )

    with pytest.raises(LoadError, match=r"No file in the share matches surv\{county\}\.zip"):
        run_loads(clean_engine, [plan_loads(clean_engine, "energy.rrc_survey", "TX")])

    assert rows(clean_engine, select(LoadRun.state, LoadRun.status)) == [
        ("TX", "failed"),
    ]


def test_page_that_is_not_a_share_fails_the_load(
    clean_engine: Engine, share_server: tuple[FakeShare, str]
) -> None:
    """A share link to a page that isn't a share page fails the load."""
    _, base_url = share_server
    add_source(
        clean_engine,
        layer="energy.oilgas_wells",
        state="TX",
        access_type="share",
        download_url=f"{base_url}/link/other",
        file_name="well{county}.zip",
        source_layer="well{county}s",
    )

    with pytest.raises(LoadError, match="is not a share page"):
        run_loads(clean_engine, [plan_loads(clean_engine, "energy.oilgas_wells", "TX")])


def test_check_link_on_a_share_lists_the_first_file(
    share_server: tuple[FakeShare, str], tmp_path: Path
) -> None:
    """Checking a share link reports the layers and fields of its first matching file."""
    share, base_url = share_server
    add_well_files(share, tmp_path)

    checked = check_link(
        "energy.oilgas_wells",
        "TX",
        f"{base_url}{SHARE_PATH}",
        "share",
        "ESRI Shapefile",
        file_name="well{county}.zip",
    )

    assert checked.format == "ESRI Shapefile"
    assert sorted((item.name, item.fields) for item in checked.layers) == [
        ("well001b", ["API"]),
        ("well001s", ["API"]),
    ]
    assert share.downloads == ["well001.zip"]


def test_check_link_on_a_share_needs_a_file_name(share_server: tuple[FakeShare, str]) -> None:
    """Checking a share link without a file name says what's missing."""
    _, base_url = share_server

    with pytest.raises(LoadError, match="needs a file name"):
        check_link(
            "energy.oilgas_wells", "TX", f"{base_url}{SHARE_PATH}", "share", "ESRI Shapefile"
        )
