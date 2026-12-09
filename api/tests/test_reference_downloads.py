"""HTTP retries and cache publication without a live provider."""

import threading
import time
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path

import httpx
import pytest

from src.reference import load
from src.reference.share import VIEW_STATE

URL = "https://user:private@example.test/features.gpkg?token=private"


@pytest.fixture
def provider_http(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[[Callable[[httpx.Request], httpx.Response]], None]:
    """Route loader requests through HTTPX without a real socket."""
    client = httpx.Client
    monkeypatch.setattr(load, "DOWNLOADS_DIR", tmp_path)

    def install(handler: Callable[[httpx.Request], httpx.Response]) -> None:
        def mock_client(**options: object) -> httpx.Client:
            return client(transport=httpx.MockTransport(handler), **options)  # type: ignore[arg-type]

        monkeypatch.setattr(httpx, "Client", mock_client)

    return install


def test_retry_after_and_backoff(provider_http: Callable, monkeypatch: pytest.MonkeyPatch) -> None:
    requests: list[str] = []
    waits: list[float] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request.method)
        if len(requests) == 1:
            return httpx.Response(429, headers={"Retry-After": "7"})
        if len(requests) == 2:
            return httpx.Response(503)
        return httpx.Response(200, headers={"ETag": '"verified"'}, stream=httpx.ByteStream(b"map"))

    provider_http(handle)
    monkeypatch.setattr(load.random, "uniform", lambda _low, high: high)
    monkeypatch.setattr(load, "wait_to_retry", lambda seconds, _ends: waits.append(seconds))

    path, version = load.download(URL)
    assert path.read_bytes() == b"map"
    assert version == '"verified"'
    assert requests == ["GET", "GET", "GET"]
    assert waits == [7, 2]


@pytest.mark.parametrize(
    ("status", "attempts", "category"),
    [
        (403, 1, "authorization_failure"),
        (404, 1, "invalid_source_definition"),
        (429, 4, "rate_limited"),
        (503, 4, "provider_unavailable"),
    ],
)
def test_retry_exhaustion_and_permanent_failures(
    status: int,
    attempts: int,
    category: str,
    provider_http: Callable,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(status)

    provider_http(handle)
    monkeypatch.setattr(load, "wait_to_retry", lambda *_args: None)

    with pytest.raises(load.ProviderRequestError, match=str(status)) as raised:
        load.download(URL)

    assert len(requests) == attempts
    diagnostics = load.failure_details(raised.value)
    assert diagnostics["error_category"] == category
    assert diagnostics["http_status"] == status
    assert "private" not in str(diagnostics)
    assert not list(load.DOWNLOADS_DIR.iterdir())


def test_rate_limit_beyond_retry_budget_is_reported(
    provider_http: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    provider_http(lambda _request: httpx.Response(429, headers={"Retry-After": "86400"}))
    monkeypatch.setattr(load, "wait_to_retry", lambda *_args: pytest.fail("unexpected retry"))
    with pytest.raises(load.ProviderRequestError, match="429"):
        load.download(URL)


def test_retry_after_accepts_http_dates() -> None:
    retry_at = datetime.now(UTC) + timedelta(seconds=30)
    assert 25 <= load.retry_after(format_datetime(retry_at, usegmt=True)) <= 30


def test_shared_download_lock_respects_waiting_load_deadline() -> None:
    lock = threading.Lock()
    token = load.LOAD_DEADLINE.set(time.monotonic() + 0.02)
    try:
        with lock, pytest.raises(load.LoadDeadlineError), load.lock_or_cancel(lock):
            pytest.fail("the waiting load acquired an already held lock")
    finally:
        load.LOAD_DEADLINE.reset(token)


@pytest.mark.parametrize("url", ["https://", "https://[unclosed", "https://example.test:bad"])
def test_invalid_provider_url_has_a_source_configuration_error(url: str) -> None:
    with pytest.raises(load.LoadError) as raised:
        load.source_url(url)
    assert load.failure_category(raised.value) == "invalid_source_definition"


@pytest.mark.parametrize(
    ("diagnostic", "category"),
    [
        ("Couldn't fetch requested layer 'wrong'!", "missing_source_layer"),
        ("Field 'power' not found.", "missing_source_field"),
        ("SSL SYSCALL error: EOF detected", "database_connectivity_failure"),
    ],
)
def test_gdal_classifies_known_diagnostics(diagnostic: str, category: str) -> None:
    assert load.failure_category(load.gdal_failure([diagnostic])) == category


class TruncatedBody(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        yield b"partial"


def test_incomplete_download_is_removed_before_retry(
    provider_http: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept = load.kept_download(URL)
    unfinished = kept.with_suffix(".part")
    attempts = 0

    def handle(_request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        assert not kept.exists()
        assert not unfinished.exists()
        if attempts == 1:
            return httpx.Response(200, headers={"Content-Length": "25"}, stream=TruncatedBody())
        return httpx.Response(200, stream=httpx.ByteStream(b"replacement"))

    provider_http(handle)
    monkeypatch.setattr(load, "wait_to_retry", lambda *_args: None)
    path, _ = load.download(URL)
    assert attempts == 2
    assert path.read_bytes() == b"replacement"
    assert not unfinished.exists()


def test_rate_limit_backoff_can_be_canceled(provider_http: Callable) -> None:
    class CancelOnWait(threading.Event):
        def wait(self, timeout: float | None = None) -> bool:
            assert timeout == 30
            self.set()
            return super().wait(timeout)

    provider_http(lambda _request: httpx.Response(429, headers={"Retry-After": "30"}))
    token = load.LOAD_CANCEL.set(CancelOnWait())
    try:
        with pytest.raises(load.LoadCanceledError):
            load.download(URL)
    finally:
        load.LOAD_CANCEL.reset(token)


def test_retry_backoff_is_bounded_by_deadline(provider_http: Callable) -> None:
    requests: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(429, headers={"Retry-After": "30"})

    provider_http(handle)
    token = load.LOAD_DEADLINE.set(time.monotonic() + 0.1)
    try:
        with pytest.raises(load.LoadDeadlineError):
            load.download(URL)
    finally:
        load.LOAD_DEADLINE.reset(token)
    assert len(requests) == 1


def test_share_retries_listing_and_file(
    provider_http: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx.Request] = []
    page = f'<form id="fileList" action="/list"><input name="{VIEW_STATE}" value="state">'
    listed = """<![CDATA[<a onclick="send('fileTable:0:dl')">data.gpkg</a>]]>"""

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) in {1, 4}:
            return httpx.Response(503)
        if len(requests) == 2:
            return httpx.Response(200, text=page)
        if len(requests) == 3:
            return httpx.Response(200, text=listed)
        return httpx.Response(200, stream=httpx.ByteStream(b"map"))

    provider_http(handle)
    monkeypatch.setattr(load, "wait_to_retry", lambda *_args: None)
    with load.load_share(URL) as share:
        path = load.download_share_file(share, "data", "data.gpkg")
    assert path.read_bytes() == b"map"
    assert [request.method for request in requests] == ["GET", "GET", "POST", "POST", "POST"]


def test_invalid_archive_is_not_cached(provider_http: Callable) -> None:
    provider_http(lambda _request: httpx.Response(200, stream=httpx.ByteStream(b"bad archive")))
    url = "https://example.test/features.zip"
    with pytest.raises(load.LoadError, match="valid ZIP") as raised:
        load.download(url)

    assert load.failure_category(raised.value) == "invalid_source_response"
    assert not list(load.DOWNLOADS_DIR.iterdir())
