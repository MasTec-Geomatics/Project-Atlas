"""Tests for the deadline every load has to finish by.

A provider server that accepts a connection and then stalls, or sends a byte now and then,
must not keep a load (and its load slot) forever.
"""

import os
import stat
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from src.reference import load
from src.reference.load import LOAD_DEADLINE, LoadError

# How long the tests give a stalled load before its deadline.
SHORT_DEADLINE = 1.0

# Longer than any test should take, so a load that ignores its deadline fails the test.
STALL = 30.0


@contextmanager
def deadline_in(seconds: float) -> Iterator[None]:
    """Give the code inside the block a load deadline ``seconds`` from now."""
    token = LOAD_DEADLINE.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        LOAD_DEADLINE.reset(token)


class DrippingHandler(BaseHTTPRequestHandler):
    """Promise a large file, then send one byte every tenth of a second."""

    def do_GET(self) -> None:
        """Send the headers, then drip the body until the client gives up."""
        self.send_response(200)
        self.send_header("Content-Length", str(10_000_000))
        self.end_headers()
        ends = time.monotonic() + STALL
        try:
            while time.monotonic() < ends:
                self.wfile.write(b"x")
                self.wfile.flush()
                time.sleep(0.1)
        except BrokenPipeError, ConnectionResetError:
            return

    def log_message(self, format: str, *args: object) -> None:
        """Keep the test output quiet."""


def test_dripping_download_stops_at_the_deadline() -> None:
    """A download that never finishes is stopped at the load's deadline."""
    http_server = ThreadingHTTPServer(("127.0.0.1", 0), DrippingHandler)
    threading.Thread(target=http_server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{http_server.server_port}/slow.zip"
    started = time.monotonic()

    try:
        with deadline_in(SHORT_DEADLINE), pytest.raises(LoadError, match="took longer"):
            load.download(url)
    finally:
        http_server.shutdown()
        http_server.server_close()
        load.delete_download(url)

    assert time.monotonic() - started < STALL / 2
    assert not load.kept_download(url).exists()


def fake_gdal_tool(folder: Path, monkeypatch: pytest.MonkeyPatch, script: str) -> None:
    """Put a stand-in ``ogr2ogr`` first on ``PATH`` that runs ``script``."""
    tool = folder / "ogr2ogr"
    tool.write_text(f"#!/bin/sh\n{script}\n")
    tool.chmod(tool.stat().st_mode | stat.S_IXUSR)
    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}{os.environ['PATH']}")


@pytest.mark.parametrize("with_progress", [False, True])
def test_stalled_gdal_tool_is_stopped_at_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, with_progress: bool
) -> None:
    """A GDAL tool that never finishes is stopped at the load's deadline."""
    fake_gdal_tool(tmp_path, monkeypatch, f"sleep {STALL:.0f}")
    progress: list[int] = []
    started = time.monotonic()

    with deadline_in(SHORT_DEADLINE), pytest.raises(LoadError, match="took longer"):
        load.run_gdal(
            "ogr2ogr",
            [],
            on_progress=(lambda done, _total: progress.append(done)) if with_progress else None,
        )

    assert time.monotonic() - started < STALL / 2


def test_gdal_gives_up_on_stalled_requests(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """GDAL cancels a web request that can't connect, or that slows to a near stop."""
    fake_gdal_tool(
        tmp_path,
        monkeypatch,
        'echo "$GDAL_HTTP_CONNECTTIMEOUT $GDAL_HTTP_LOW_SPEED_TIME $GDAL_HTTP_LOW_SPEED_LIMIT"',
    )

    printed = load.run_gdal("ogr2ogr", [])

    assert printed.split() == [
        load.GDAL_CONNECT_TIMEOUT,
        load.GDAL_LOW_SPEED_TIME,
        load.GDAL_LOW_SPEED_LIMIT,
    ]
