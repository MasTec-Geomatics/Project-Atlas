"""Tests for the deadline every load has to finish by.

A provider server that sends a byte now and then must not keep a load (and its load slot)
forever. The slow server is the nginx provider server's ``/slow/`` address, which sends one
byte a second (tests/nginx.conf).
"""

import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

import pytest

from src.reference import load
from src.reference.load import LOAD_DEADLINE, LoadError
from tests.conftest import Provider

# How long the tests give a stalled load before its deadline.
SHORT_DEADLINE = 1.0

# Longer than any test should take, so a load that ignores its deadline fails the test.
STALL = 30.0

# Far more than the slow server sends in ``STALL`` seconds, at one byte a second.
LARGE_FILE_SIZE = 10_000


@contextmanager
def deadline_in(seconds: float) -> Iterator[None]:
    """Give the code inside the block a load deadline ``seconds`` from now."""
    token = LOAD_DEADLINE.set(time.monotonic() + seconds)
    try:
        yield
    finally:
        LOAD_DEADLINE.reset(token)


def slow_file(provider: Provider) -> str:
    """Serve a large file from the slow server and return its link."""
    (provider.folder / "large.zip").write_bytes(b"x" * LARGE_FILE_SIZE)
    return f"{provider.slow_url}/large.zip"


def test_dripping_download_stops_at_the_deadline(provider: Provider) -> None:
    """A download that never finishes is stopped at the load's deadline."""
    url = slow_file(provider)
    started = time.monotonic()

    try:
        with deadline_in(SHORT_DEADLINE), pytest.raises(LoadError, match="took longer"):
            load.download(url)
    finally:
        load.delete_download(url)

    assert time.monotonic() - started < STALL / 2
    assert not load.kept_download(url).exists()


@pytest.mark.parametrize("with_progress", [False, True])
def test_stalled_gdal_tool_is_stopped_at_the_deadline(
    provider: Provider, tmp_path: Path, *, with_progress: bool
) -> None:
    """A GDAL tool still reading from a slow server is stopped at the load's deadline."""
    url = slow_file(provider)
    progress: list[int] = []
    started = time.monotonic()

    with deadline_in(SHORT_DEADLINE), pytest.raises(LoadError, match="took longer"):
        load.run_gdal(
            "ogr2ogr",
            ["-f", "GPKG", str(tmp_path / "copy.gpkg"), f"/vsicurl/{url}"],
            on_progress=(lambda done, _total: progress.append(done)) if with_progress else None,
        )

    assert time.monotonic() - started < STALL / 2


def test_gdal_gives_up_on_a_request_that_slows_to_a_near_stop(
    provider: Provider, monkeypatch: pytest.MonkeyPatch
) -> None:
    """GDAL cancels a web request that averages too few bytes a second, with no deadline hit.

    The real limit is under 1 byte a second for 5 minutes; the test asks for 100 bytes a
    second over 2 seconds, so the one-byte-a-second server falls short quickly.
    """
    monkeypatch.setattr(load, "GDAL_LOW_SPEED_TIME", "2")
    monkeypatch.setattr(load, "GDAL_LOW_SPEED_LIMIT", "100")
    url = slow_file(provider)
    started = time.monotonic()

    with pytest.raises(LoadError):
        load.run_gdal("ogrinfo", ["-so", f"/vsicurl/{url}"])

    assert time.monotonic() - started < STALL / 2
