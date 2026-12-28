import socket
import time
from collections.abc import Generator
from dataclasses import dataclass, field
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

from merit_api import dem
from merit_api.app import create_app
from merit_api.config import AppConfig

_LAST_MODIFIED = "Wed, 24 Jun 2026 15:08:08 GMT"
_WEST, _NORTH = 1_600_000, 500_000
_NODATA = -32767.0


@dataclass
class Origin:
    data: bytes
    replacement: bytes
    etag: str = '"v1"'
    failure: str = ""
    requests: list[tuple[str, str | None]] = field(default_factory=list)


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
    with rasterio.open(raw, "r+") as dataset:
        cells[128, 128] = 3
        dataset.write(cells, 1)
    replacement = tmp_path / "replacement.tif"
    copy(raw, replacement, driver="COG", BLOCKSIZE=128, COMPRESS="NONE", OVERVIEWS="NONE")
    state = Origin(cog.read_bytes(), replacement.read_bytes())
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
            state.requests.append(("HEAD", self.headers.get("If-Match")))
            self._send_headers(200, len(state.data))

        def do_GET(self) -> None:
            match = self.headers.get("If-Match")
            state.requests.append(("GET", match))
            if (
                state.failure == "replaced"
                and sum(method == "GET" for method, _ in state.requests) == 2
            ):
                state.etag = '"v2"'
                state.data = state.replacement
            if match != state.etag:
                self._send_headers(412, 0)
                return
            start, end = map(int, self.headers["Range"].removeprefix("bytes=").split("-"))
            if start > 0 and state.failure == "precondition":
                self._send_headers(412, 0)
                return
            end = min(end, len(state.data) - 1)
            payload = state.data[start : end + 1]
            extent = f"bytes {start}-{end}/{len(state.data)}"
            self._send_headers(206, len(payload), extent)
            if state.failure == "truncated-open" or (
                start > 0 and state.failure in {"stalled", "truncated"}
            ):
                _ = self.wfile.write(payload[:1])
                if state.failure == "stalled":
                    _ = finish.wait(8)
                self.close_connection = True
                return
            _ = self.wfile.write(payload)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
    thread.start()
    monkeypatch.setattr(dem, "_DEM_PATH", f"http://127.0.0.1:{server.server_port}/source.tif")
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


def _sample(client: TestClient, pixels: list[tuple[int, int]] | None = None) -> Response:
    if pixels is None:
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
    original = origin.data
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
        assert all(match == '"v1"' for method, match in origin.requests if method == "GET")
        requests = len(origin.requests)
        assert _sample(client).json()["data"] == body["data"]
        assert origin.requests[requests:].count(("HEAD", None)) == 1
        origin.etag = '"v2"'
        origin.data = origin.replacement
        new_version = _sample(client)
        assert new_version.status_code == 200
        assert new_version.json()["source"]["etag"] == '"v2"'
        assert new_version.json()["data"]["points"][0]["elevation_m"] == 3
        assert ("GET", '"v2"') in origin.requests

    path = tmp_path / "local.tif"
    _ = path.write_bytes(original)
    monkeypatch.setattr(dem, "_DEM_PATH", str(path))
    with _client() as client:
        local = _sample(client).json()
        assert "etag" not in local["source"]
        assert local["data"] == body["data"]


@pytest.mark.parametrize("failure", ["replaced", "stalled", "truncated"])
def test_remote_failure_is_retryable_and_never_returns_blank_points(
    origin: Origin, failure: str
) -> None:
    origin.failure = failure
    with _client() as client:
        started = time.monotonic()
        response = _sample(client)
        if failure == "stalled":
            assert time.monotonic() - started < 20
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "not_ready"
        assert "data" not in response.json()
        matches = [match for method, match in origin.requests if method == "GET"]
        assert len(matches) >= 2
        assert all(match == '"v1"' for match in matches)
        origin.failure = ""
        assert _sample(client).status_code == 200


def test_unreachable_remote_source_is_retryable(monkeypatch: pytest.MonkeyPatch) -> None:
    with socket.socket() as unused, _client() as client:
        unused.bind(("127.0.0.1", 0))
        monkeypatch.setattr(
            dem, "_DEM_PATH", f"http://127.0.0.1:{unused.getsockname()[1]}/source.tif"
        )
        response = _sample(client)
        assert response.status_code == 503
        assert response.json()["error"]["code"] == "not_ready"
        assert "data" not in response.json()


def test_truncated_cog_header_does_not_poison_same_version_cache(origin: Origin) -> None:
    origin.failure = "truncated-open"
    with _client() as client:
        failed = _sample(client, [(10, 10)])
        assert failed.status_code == 503
        assert "data" not in failed.json()
        origin.failure = ""
        recovered = _sample(client, [(10, 10)])
        assert recovered.status_code == 200
        assert recovered.json()["source"]["etag"] == '"v1"'
        assert recovered.json()["data"]["points"][0]["status"] == "ok"


@pytest.mark.parametrize("failure", ["precondition", "truncated"])
def test_unavailable_cog_tile_index_is_not_nodata(
    origin: Origin, tmp_path: Path, failure: str
) -> None:
    raw, cog = tmp_path / "sparse.tif", tmp_path / "sparse-cog.tif"
    with rasterio.open(
        raw,
        "w",
        driver="GTiff",
        width=8192,
        height=8192,
        count=1,
        dtype="float32",
        crs=dem.MRDEM_CRS,
        transform=from_origin(_WEST, _NORTH, 30, 30),
        nodata=_NODATA,
        SPARSE_OK="YES",
        tiled=True,
        blockxsize=128,
        blockysize=128,
    ) as dataset:
        dataset.write(np.full((128, 128), 22, dtype=np.float32), 1, window=((0, 128), (0, 128)))
    copy(
        raw,
        cog,
        driver="COG",
        BLOCKSIZE=128,
        SPARSE_OK="YES",
        COMPRESS="DEFLATE",
        BIGTIFF="YES",
        OVERVIEWS="NONE",
    )
    origin.data = cog.read_bytes()
    origin.failure = failure
    with _client() as client:
        failed = _sample(client, [(10, 10)])
        assert failed.status_code == 503
        assert "data" not in failed.json()
        origin.failure = ""
        recovered = _sample(client, [(10, 10)])
        assert recovered.status_code == 200
        assert recovered.json()["data"]["points"][0]["elevation_m"] == 22
