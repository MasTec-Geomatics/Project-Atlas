"""HTTP retries and cache publication without a live provider."""

import io
import threading
import time
import zipfile
from collections.abc import Callable, Iterator
from compression.zstd import ZstdError
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from types import SimpleNamespace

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
        with (
            lock,
            pytest.raises(load.LoadDeadlineError),
            load.lock_or_cancel(lock, load.deadline()),
        ):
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


@pytest.mark.parametrize("standalone", [False, True])
def test_retry_backoff_is_bounded_by_deadline(
    provider_http: Callable, monkeypatch: pytest.MonkeyPatch, *, standalone: bool
) -> None:
    requests: list[httpx.Request] = []
    waits: list[float] = []
    now = 100.0

    def sleep(seconds: float) -> None:
        nonlocal now
        waits.append(seconds)
        now += seconds

    @contextmanager
    def acquire(_lock: threading.Lock, ends: float) -> Iterator[None]:
        nonlocal now
        assert ends == 110
        now += 3
        yield

    def handle(request: httpx.Request) -> httpx.Response:
        nonlocal now
        requests.append(request)
        now += 2
        return httpx.Response(429, headers={"Retry-After": "30"})

    provider_http(handle)
    monkeypatch.setattr(load, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep))
    monkeypatch.setattr(load, "lock_or_cancel", acquire)
    monkeypatch.setattr(load, "DownloadStopper", lambda _ends: NullStopper())
    monkeypatch.setattr(
        load, "settings", load.settings.model_copy(update={"reference_load_timeout": 10})
    )
    token = load.LOAD_DEADLINE.set(None if standalone else 110)
    try:
        with pytest.raises(load.LoadDeadlineError):
            load.download(URL)
    finally:
        load.LOAD_DEADLINE.reset(token)

    assert waits == [5]
    assert len(requests) == 1


class NullStopper:
    def __enter__(self) -> NullStopper:
        return self

    def __exit__(self, *_args: object) -> None:
        pass

    def trace(self, *_args: object) -> None:
        pass


def test_share_retries_listing_and_file(
    provider_http: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx.Request] = []
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("dataset.shp", b"map")
    body = content.getvalue()
    page = f'<form id="fileList" action="/list"><input name="{VIEW_STATE}" value="state">'
    listed = (
        '<update id="fileTable">'
        """<![CDATA[<a onclick="send('fileTable:0:dl')">data</a>]]>"""
        "</update>"
    )

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) in {1, 4}:
            return httpx.Response(503)
        if len(requests) == 2:
            return httpx.Response(200, text=page)
        if len(requests) == 3:
            return httpx.Response(200, text=listed)
        return httpx.Response(200, stream=httpx.ByteStream(body))

    provider_http(handle)
    monkeypatch.setattr(load, "wait_to_retry", lambda *_args: None)
    with load.load_share(URL) as share:
        path = load.download_share_file(share, "data", "data")
    assert path.read_bytes() == body
    assert [request.method for request in requests] == ["GET", "GET", "POST", "POST", "POST"]
    assert len({request.extensions["trace"] for request in requests}) == 1


def test_invalid_archive_is_not_cached(provider_http: Callable) -> None:
    provider_http(lambda _request: httpx.Response(200, stream=httpx.ByteStream(b"bad archive")))
    url = "https://example.test/features.v1.ZIP?download=1"
    with pytest.raises(load.LoadError, match="valid ZIP") as raised:
        load.download(url)

    assert load.failure_category(raised.value) == "invalid_source_response"
    assert not list(load.DOWNLOADS_DIR.iterdir())


def test_asctime_retry_after(monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = datetime(1994, 11, 6, 8, 49, 7, tzinfo=UTC)
    monkeypatch.setattr(load, "datetime", SimpleNamespace(now=lambda _tz: fixed))
    assert load.retry_after("Sun Nov  6 08:49:37 1994") == 30
    assert load.retry_after("invalid date") == 0


@pytest.mark.parametrize("filename", ["features.v1.zip", "download"])
def test_corrupt_zip_data_is_rejected_and_evicted(provider_http: Callable, filename: str) -> None:
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("dataset.gpkg", b"original data")
    good = content.getvalue()
    bad = good.replace(b"original data", b"corrupted abc")
    assert zipfile.is_zipfile(io.BytesIO(bad))
    url = f"https://example.test/{filename}"
    kept = load.kept_download(url)
    kept.write_bytes(bad)
    version = kept.with_suffix(".version")
    version.write_text("stale")

    def respond(_request: httpx.Request) -> httpx.Response:
        assert not kept.exists()
        assert not version.exists()
        return httpx.Response(200, stream=httpx.ByteStream(bad))

    provider_http(respond)
    with pytest.raises(load.LoadError, match="valid ZIP"):
        load.download(url)
    assert not list(load.DOWNLOADS_DIR.iterdir())

    provider_http(lambda _request: httpx.Response(200, stream=httpx.ByteStream(good)))
    assert load.download(url)[0].read_bytes() == good
    assert load.link_suffix("https://example.test/region.osm.pbf") == ".osm.pbf"


def test_expired_scan_retry_budget_still_checks_each_url(provider_http: Callable) -> None:
    attempts: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        attempts.append(request.url.path)
        return httpx.Response(503 if request.url.path == "/unavailable" else 200)

    provider_http(respond)
    retry_until = time.monotonic()
    assert "503" in (load.current_version("https://example.test/unavailable", retry_until)[1] or "")
    assert load.current_version("https://example.test/available", retry_until)[:2] == (None, None)
    assert attempts == ["/unavailable", "/available"]


@pytest.mark.parametrize(
    ("status", "headers", "error"),
    [
        (200, {"ETag": '"v2"'}, None),
        (200, {"Content-Type": "text/html", "ETag": '"login"'}, "web page"),
        (206, {"ETag": '"partial"'}, "partial file"),
        (200, {"Content-Range": "bytes 0-5/10", "ETag": '"partial"'}, "partial file"),
    ],
)
def test_version_probe_uses_file_headers_without_reading_body(
    provider_http: Callable, status: int, headers: dict[str, str], error: str | None
) -> None:
    class UnreadBody(httpx.SyncByteStream):
        def __iter__(self) -> Iterator[bytes]:
            pytest.fail("version probe read the response body")

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["accept-encoding"] == "identity"
        return httpx.Response(status, headers=headers, stream=UnreadBody())

    provider_http(respond)
    version, problem, _ = load.current_version(URL, time.monotonic())
    if error is None:
        assert (version, problem) == ('"v2"', None)
    else:
        assert version is None
        assert error in (problem or "")


@pytest.mark.parametrize("canceled", [False, True])
def test_cache_metadata_is_cleaned_if_publication_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, canceled: bool
) -> None:
    kept = tmp_path / "data"
    version_file = kept.with_suffix(".version")
    started = time.monotonic()
    ends = started + 10
    now = started
    cancel = threading.Event()
    write_text = Path.write_text

    def write_version(path: Path, value: str) -> int:
        nonlocal now
        result = write_text(path, value)
        if canceled:
            cancel.set()
        else:
            now = ends
        return result

    def transfer(unfinished: Path, _ends: float) -> str:
        unfinished.write_bytes(b"data")
        return '"v2"'

    monkeypatch.setattr(load, "DOWNLOADS_DIR", tmp_path)
    monkeypatch.setattr(load, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(Path, "write_text", write_version)
    token = load.LOAD_CANCEL.set(cancel)
    try:
        with pytest.raises(load.LoadCanceledError if canceled else load.LoadDeadlineError):
            load.keep_download(kept, transfer, ends, expect_zip=False, version_file=version_file)
    finally:
        load.LOAD_CANCEL.reset(token)
    assert not list(tmp_path.iterdir())


def test_zip_validation_is_reused_for_the_same_published_artifact(
    provider_http: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("dataset.gpkg", b"original")
    good = content.getvalue()
    provider_http(lambda _request: httpx.Response(200, stream=httpx.ByteStream(good)))
    validate = load.valid_zip
    validated: list[Path] = []

    def validate_once(path: Path, ends: float) -> bool:
        validated.append(path)
        return validate(path, ends)

    monkeypatch.setattr(load, "valid_zip", validate_once)
    url = "https://example.test/features.zip"
    cached = load.download(url)[0]
    assert load.download(url)[0] == cached
    assert validated == [cached.with_suffix(".part")]

    replacement = cached.with_suffix(".replacement")
    replacement.write_bytes(good)
    replacement.replace(cached)
    assert load.download(url)[0] == cached
    assert validated == [cached.with_suffix(".part"), cached]


def test_zip_with_invalid_utf8_name_is_evicted(provider_http: Callable) -> None:
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w") as archive:
        archive.writestr("é.shp", b"map")
    invalid = content.getvalue().replace("é".encode(), b"\xff\xfe")
    url = "https://example.test/malformed.zip"
    kept = load.kept_download(url)
    kept.write_bytes(invalid)
    kept.with_suffix(".version").write_text('"stale"')

    provider_http(lambda _request: httpx.Response(200, stream=httpx.ByteStream(invalid)))
    with pytest.raises(load.LoadError, match="valid ZIP"):
        load.download(url)
    assert not list(load.DOWNLOADS_DIR.iterdir())


def test_version_observation_time_precedes_response_cleanup(
    provider_http: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    observed = datetime(2026, 12, 9, tzinfo=UTC)
    now = observed

    class DelayedClose(httpx.SyncByteStream):
        def close(self) -> None:
            nonlocal now
            now += timedelta(seconds=1)

    provider_http(
        lambda _request: httpx.Response(200, headers={"ETag": '"v2"'}, stream=DelayedClose())
    )
    monkeypatch.setattr(load, "datetime", SimpleNamespace(now=lambda _zone: now))

    assert load.current_version(URL, time.monotonic()) == ('"v2"', None, observed)
    assert now > observed


def test_version_probe_reports_its_own_deadline(
    provider_http: Callable, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0

    def timeout(_request: httpx.Request) -> httpx.Response:
        nonlocal now
        now = load.DOWNLOAD_TIMEOUT_SECONDS
        raise httpx.ReadTimeout("expired")

    provider_http(timeout)
    monkeypatch.setattr(load, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(load, "DownloadStopper", lambda _ends: NullStopper())

    version, error, _ = load.current_version(URL, 120)
    assert (version, error) == (None, "The provider version check timed out.")


def test_check_link_uses_one_deadline_from_download_through_inspection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0
    cached = tmp_path / "source"
    cached.write_bytes(b"map")

    def download(_url: str, _progress: load.Counted | None) -> tuple[Path, None]:
        nonlocal now
        assert load.deadline() == 10
        now = 10
        return cached, None

    def unexpected_process(*_args: object, **_kwargs: object) -> None:
        pytest.fail("started GDAL after the Check Link deadline")

    monkeypatch.setattr(load, "download", download)
    monkeypatch.setattr(load, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(load.shutil, "which", lambda _tool: "/usr/bin/ogrinfo")
    monkeypatch.setattr(load.subprocess, "Popen", unexpected_process)
    monkeypatch.setattr(
        load,
        "settings",
        load.settings.model_copy(
            update={"reference_work_dir": tmp_path, "reference_load_timeout": 10}
        ),
    )
    with pytest.raises(load.LoadDeadlineError):
        load.check_link("hydro.wetlands", "TX", URL, "file", "GPKG")
    assert load.LOAD_DEADLINE.get() is None


@pytest.mark.parametrize("has_table", [False, True])
def test_share_listing_requires_the_file_table_update(
    provider_http: Callable, *, has_table: bool
) -> None:
    page = f'<form id="fileList" action="/"><input name="{VIEW_STATE}" value="old">'
    state = '<update id="form:javax.faces.ViewState:0"><![CDATA[new]]></update>'
    table = '<update id="form:fileTable"><![CDATA[<table></table>]]></update>'
    changes = state + (table if has_table else "")
    response = f"<partial-response><changes>{changes}</changes></partial-response>"

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=page if request.method == "GET" else response)

    provider_http(respond)
    if has_table:
        with load.load_share(URL) as share:
            assert not share.files
            assert share.view_state == "new"
    else:
        with pytest.raises(load.ShareError, match="valid share listing"), load.load_share(URL):
            pytest.fail("accepted a share response without a fileTable update")


def test_zstandard_zip_cache_evicts_bad_frames_and_accepts_valid_member(
    provider_http: Callable,
) -> None:
    name = "dataset.shp"
    content = io.BytesIO()
    with zipfile.ZipFile(content, "w", compression=zipfile.ZIP_ZSTANDARD) as archive:
        archive.writestr(name, b"map")
    valid = content.getvalue()
    start = 30 + len(name)
    corrupt = valid[:start] + b"BAD!" + valid[start + 4 :]
    with zipfile.ZipFile(io.BytesIO(corrupt)) as archive, pytest.raises(ZstdError):
        archive.read(name)

    url = "https://example.test/archive.zip"
    cached = load.kept_download(url)
    cached.write_bytes(corrupt)
    cached.with_suffix(".version").write_text("bad")
    provider_http(lambda _request: httpx.Response(200, stream=httpx.ByteStream(corrupt)))
    with pytest.raises(load.LoadError, match="valid ZIP"):
        load.download(url)
    assert not list(cached.parent.iterdir())

    provider_http(lambda _request: httpx.Response(200, stream=httpx.ByteStream(valid)))
    assert load.download(url)[0].read_bytes() == valid
