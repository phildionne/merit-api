import time
from collections.abc import Generator
from dataclasses import dataclass, field
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Event, Thread
from typing import final, override

import numpy as np
import pytest
import rasterio
from fastapi.testclient import TestClient
from httpx2 import Response
from rasterio.shutil import copy
from rasterio.transform import from_origin
from rasterio.warp import transform

from merit_api import dem, remote
from merit_api.app import create_app
from merit_api.config import AppConfig

_LAST_MODIFIED = "Wed, 24 Jun 2026 15:08:08 GMT"
_WEST, _NORTH = 1_600_000, 500_000
_NODATA = -32767.0


@dataclass
class Origin:
    data: bytes
    etag: str = '"v1"'
    failure: str = ""
    requests: list[tuple[str, str | None, int]] = field(default_factory=list)


@pytest.fixture
def origin(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[Origin]:
    raw, cog = tmp_path / "raw.tif", tmp_path / "cog.tif"
    cells = np.random.default_rng(1).uniform(100, 101, (384, 384)).astype(np.float32)
    cells[128, 128] = 2
    cells[250:255, 250:255] = _NODATA
    with rasterio.open(
        raw,
        "w",
        driver="GTiff",
        width=384,
        height=384,
        count=1,
        dtype="float32",
        crs=dem.MRDEM_CRS,
        transform=from_origin(_WEST, _NORTH, 30, 30),
        nodata=_NODATA,
    ) as dataset:
        dataset.write(cells, 1)
    copy(raw, cog, driver="COG", BLOCKSIZE=128, COMPRESS="NONE", OVERVIEWS="NONE")
    state = Origin(cog.read_bytes())
    finish = Event()

    @final
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        @override
        def log_message(self, format: str, *args: object) -> None:
            pass

        def _send_headers(self, status: int, size: int, extent: str | None = None) -> None:
            self.send_response(status)
            self.send_header("Content-Length", str(size))
            self.send_header("ETag", state.etag)
            self.send_header("Last-Modified", _LAST_MODIFIED)
            if extent is not None:
                self.send_header("Content-Range", extent)
            self.end_headers()

        def do_HEAD(self) -> None:
            state.requests.append(("HEAD", None, self.client_address[1]))
            self._send_headers(200, len(state.data))

        def do_GET(self) -> None:
            match = self.headers.get("If-Match")
            state.requests.append(("GET", match, self.client_address[1]))
            if (
                state.failure in {"replaced", "wrong-etag"}
                and sum(method == "GET" for method, _, _ in state.requests) == 2
            ):
                state.etag = '"v2"'
            if match != state.etag and state.failure != "wrong-etag":
                self._send_headers(412, 0)
                return
            start, end = map(int, self.headers["Range"].removeprefix("bytes=").split("-"))
            payload = state.data[start : end + 1]
            if state.failure == "whole-object":
                self._send_headers(200, len(state.data))
                self.close_connection = True
                return
            extent = f"bytes {start}-{end}/{len(state.data)}"
            self._send_headers(206, len(payload), extent)
            if state.failure in {"stalled", "truncated"}:
                _ = self.wfile.write(payload[:1])
                if state.failure == "stalled":
                    _ = finish.wait(3)
                self.close_connection = True
                return
            _ = self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    monkeypatch.setattr(dem, "_DEM_PATH", f"https://127.0.0.1:{server.server_port}/source.tif")
    monkeypatch.setattr(remote, "HTTPSConnection", HTTPConnection)
    try:
        yield state
    finally:
        dem.close_dataset()
        finish.set()
        server.shutdown()
        server.server_close()
        thread.join()


def _client() -> TestClient:
    return TestClient(create_app(AppConfig(api_key="test")))


def _sample(client: TestClient) -> Response:
    pixels = [(127, 127), (128, 128), (252, 252), (383, 383), (-2, 0), (127, 127)]
    lng, lat = transform(
        dem.MRDEM_CRS,
        "EPSG:4326",
        [_WEST + (col + 0.5) * 30 for _, col in pixels],
        [_NORTH - (row + 0.5) * 30 for row, _ in pixels],
    )[:2]
    return client.post(
        "/elevations",
        headers={"X-API-Key": "test"},
        json={
            "points": [
                {"id": str(index), "coordinates": coords}
                for index, coords in enumerate(zip(lng, lat))
            ]
        },
    )


def test_remote_matches_local_and_preserves_version_and_block_edges(
    origin: Origin, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with _client() as client:
        remote_response = _sample(client)
        assert remote_response.status_code == 200
        body = remote_response.json()
        assert body["source"]["etag"] == '"v1"'
        assert body["source"]["last_modified"] == _LAST_MODIFIED
        points = body["data"]["points"]
        assert [point["status"] for point in points] == [
            "ok",
            "ok",
            "nodata",
            "ok",
            "out_of_coverage",
            "ok",
        ]
        assert points[0] == {"id": "0", "status": "ok", "elevation_m": 2}
        assert len({port for _, _, port in origin.requests}) == 1
        assert all(match == '"v1"' for method, match, _ in origin.requests if method == "GET")
        requests = len(origin.requests)
        assert _sample(client).json()["data"] == body["data"]
        assert origin.requests[requests:] == [origin.requests[0]]
        origin.etag = '"v2"'
        new_version = _sample(client)
        assert new_version.status_code == 200
        assert new_version.json()["source"]["etag"] == '"v2"'
        assert any(match == '"v2"' for _, match, _ in origin.requests)

    path = tmp_path / "local.tif"
    _ = path.write_bytes(origin.data)
    monkeypatch.setattr(dem, "_DEM_PATH", str(path))
    with _client() as client:
        local = _sample(client).json()
        assert "etag" not in local["source"]
        assert local["data"] == body["data"]


@pytest.mark.parametrize(
    "failure", ["replaced", "wrong-etag", "whole-object", "stalled", "truncated", "unreachable"]
)
def test_remote_failure_is_retryable_and_never_returns_blank_points(
    origin: Origin, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    origin.failure = failure
    if failure == "stalled":
        monkeypatch.setattr(dem, "REQUEST_TIMEOUT_S", 0.3)
    if failure == "unreachable":

        def refuse(_: HTTPConnection) -> None:
            raise ConnectionRefusedError

        monkeypatch.setattr(HTTPConnection, "connect", refuse)
    with _client() as client:
        started = time.monotonic()
        response = _sample(client)
        if failure == "stalled":
            assert time.monotonic() - started < 1.5
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "not_ready"
        assert "data" not in response.json()
        if failure in {"replaced", "wrong-etag"}:
            assert [match for method, match, _ in origin.requests if method == "GET"] == [
                '"v1"',
                '"v1"',
            ]


def test_connection_attempt_cannot_hold_the_reader_past_the_deadline(
    origin: Origin, monkeypatch: pytest.MonkeyPatch
) -> None:
    release, connected = Event(), Event()
    connect = HTTPConnection.connect

    def slow_connect(connection: HTTPConnection) -> None:
        _ = release.wait(3)
        connect(connection)
        connected.set()

    monkeypatch.setattr(HTTPConnection, "connect", slow_connect)
    monkeypatch.setattr(dem, "REQUEST_TIMEOUT_S", 0.2)
    with _client() as client:
        try:
            started = time.monotonic()
            response = _sample(client)
            assert time.monotonic() - started < 1.5
            assert response.status_code == 503
            assert response.json()["error"]["code"] == "not_ready"
            assert not connected.is_set()
            assert not origin.requests
        finally:
            release.set()
        assert connected.wait(1)
        monkeypatch.setattr(dem, "REQUEST_TIMEOUT_S", 5)
        assert _sample(client).status_code == 200


def test_connection_thread_start_failure_does_not_poison_the_reader(
    origin: Origin, monkeypatch: pytest.MonkeyPatch
) -> None:
    @final
    class BrokenThread(Thread):
        @override
        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    with _client() as client:
        monkeypatch.setattr(remote, "Thread", BrokenThread)
        response = _sample(client)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "not_ready"
        assert not origin.requests
        monkeypatch.setattr(remote, "Thread", Thread)
        assert _sample(client).status_code == 200
