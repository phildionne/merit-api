import asyncio
import json
import os
import uuid
from collections import deque
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import rasterio
from fastapi.testclient import TestClient
from httpx2 import Response as HttpxResponse
from rasterio.errors import RasterioIOError
from rasterio.transform import from_origin
from rasterio.warp import transform
from rasterio.windows import Window

from merit_api import app as app_module
from merit_api.config import AppConfig


@pytest.fixture
def make_client() -> Callable[..., TestClient]:
    def _make_client(**overrides: object) -> TestClient:
        config = AppConfig(
            api_key=overrides.pop("api_key", "test-api-key"),
            max_request_body_bytes=overrides.pop("max_request_body_bytes", 2_000_000),
            allowed_origins=overrides.pop("allowed_origins", ["*"]),
            trust_x_request_id=overrides.pop("trust_x_request_id", True),
            enable_docs=overrides.pop("enable_docs", True),
        )
        assert not overrides
        return TestClient(app_module.create_app(config))

    return _make_client


def _assert_envelope(payload: dict[str, object], total_points: int) -> None:
    assert payload["version"] == 1
    assert "source" in payload
    assert payload["source"]["provider"] == "mrdem"
    assert payload["source"]["max_compression_error_m"] == 0.05
    assert "generated_at" in payload["source"]
    assert "request_id" in payload["source"]
    assert payload["source"]["generated_at"].endswith("Z")
    assert "line_length_m" not in payload
    assert "quality" in payload
    assert "data" in payload
    assert set(payload["data"].keys()) == {"points"}
    assert len(payload["data"]["points"]) == total_points
    for point in payload["data"]["points"]:
        assert set(point.keys()) == {"id", "elevation_m", "status"}


def _assert_error(response: HttpxResponse, code: str, status_code: int) -> dict[str, object]:
    assert response.status_code == status_code
    body = response.json()
    assert body["error"]["code"] == code
    assert "message" in body["error"]
    assert "request_id" in body
    assert response.headers["x-request-id"] == body["request_id"]
    return body


def _elevations_request(points: list[dict[str, object]]) -> dict[str, object]:
    return {"points": points}


def _sample_point(point_id: str, lng: float, lat: float) -> dict[str, object]:
    return {"id": point_id, "coordinates": [lng, lat]}


def test_health_is_liveness_only(make_client: Callable[..., TestClient]) -> None:
    with (
        patch.object(app_module.dem, "_open_dataset", side_effect=RasterioIOError("dem missing")),
        make_client() as client,
    ):
        response = client.get("/health")

    assert response.status_code == 200
    assert response.json() == {"ok": True, "status": "alive"}


def test_ready_returns_service_specific_checks(
    make_client: Callable[..., TestClient],
) -> None:
    with (
        patch.object(app_module.dem, "_open_dataset", side_effect=RasterioIOError("dem missing")),
        make_client() as client,
    ):
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {
        "ok": False,
        "status": "not_ready",
        "checks": {"api_key": True, "dem": False},
    }


def test_ready_returns_503_when_api_key_not_configured(
    make_client: Callable[..., TestClient],
) -> None:
    with (
        patch.object(app_module.dem, "_open_dataset", return_value=object()),
        make_client(api_key="") as client,
    ):
        response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {
        "ok": False,
        "status": "not_ready",
        "checks": {"api_key": False, "dem": True},
    }


@pytest.fixture
def mrdem_source(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    source = tmp_path / "mrdem.tif"
    with rasterio.open(
        source,
        "w",
        driver="COG",
        width=3,
        height=3,
        count=1,
        dtype="float32",
        crs="EPSG:3979",
        transform=from_origin(1_700_000, 400_000, 30, 30),
        nodata=-32767,
        compress="NONE",
        blocksize=128,
    ) as dst:
        dst.write(np.array([[100, 200, 300], [400, 500, 600], [700, 800, 900]], np.float32), 1)
    monkeypatch.setattr(app_module.dem, "_DEM_PATH", str(source))
    monkeypatch.setattr(app_module.dem, "_dataset", None)
    return source


@pytest.mark.parametrize("failure", ["missing", "corrupt", "truncated"])
def test_ready_rejects_invalid_source(
    make_client: Callable[..., TestClient], mrdem_source: Path, failure: str
) -> None:
    if failure == "corrupt":
        _ = mrdem_source.write_bytes(b"not a raster")
    elif failure == "missing":
        mrdem_source.unlink()
    else:
        with rasterio.open(mrdem_source) as source:
            offset = int(source.get_tag_item("BLOCK_OFFSET_0_0", "TIFF", bidx=1))
        with mrdem_source.open("r+b") as file:
            _ = file.truncate(offset)
        with rasterio.open(mrdem_source) as source:
            assert source.count == 1
            with pytest.raises(RasterioIOError):
                _ = source.read(1, window=Window.from_slices((0, 1), (0, 1)))

    with make_client() as client:
        response = client.get("/ready")
        assert response.status_code == 503
        assert response.json() == {
            "ok": False,
            "status": "not_ready",
            "checks": {"api_key": True, "dem": False},
        }
        assert app_module.dem._dataset is None
        elevation = client.post(
            "/elevations",
            headers={"X-API-Key": "test-api-key"},
            json=_elevations_request([_sample_point("west", -71.9996, 46.9996)]),
        )
        _ = _assert_error(elevation, "not_ready", 503)


def test_valid_cog_is_ready_without_reopening_and_samples_neighborhood(
    make_client: Callable[..., TestClient], mrdem_source: Path
) -> None:
    with (
        patch.object(rasterio, "open", wraps=rasterio.open) as open_dataset,
        make_client() as client,
    ):
        first = client.get("/ready")
        assert first.status_code == 200
        assert first.json()["checks"] == {"api_key": True, "dem": True}
        assert open_dataset.call_count == 1
        assert Path(open_dataset.call_args.args[0]) == mrdem_source
        for _ in range(3):
            assert client.get("/ready").status_code == 200
        assert open_dataset.call_count == 1
        projected = transform("EPSG:3979", "EPSG:4326", [1_700_045], [399_955])
        lngs, lats = projected[0], projected[1]
        elevation = client.post(
            "/elevations",
            headers={"X-API-Key": "test-api-key"},
            json=_elevations_request([_sample_point("center", lngs[0], lats[0])]),
        )
        assert elevation.status_code == 200
        assert elevation.json()["data"]["points"] == [
            {"id": "center", "elevation_m": 100.0, "status": "ok"},
        ]


def _write_supplement_cog(
    path: Path, *, west: int, value: float = 50, nodata_cols: int = 3
) -> None:
    with rasterio.open(
        path,
        "w",
        driver="COG",
        width=7,
        height=3,
        count=1,
        dtype="float32",
        crs="EPSG:3979",
        transform=from_origin(west, 400_000, 30, 30),
        nodata=-32767,
        compress="NONE",
    ) as dst:
        data = np.full((3, 7), -32767, dtype=np.float32)
        data[:, nodata_cols:] = value
        dst.write(data, 1)


def test_ordered_supplements_add_coverage_without_changing_primary_results(
    make_client: Callable[..., TestClient], mrdem_source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = mrdem_source.with_name("first.tif")
    second = mrdem_source.with_name("second.tif")
    _write_supplement_cog(first, west=1_699_850)
    _write_supplement_cog(second, west=1_699_820, value=70, nodata_cols=0)
    projected = transform(
        "EPSG:3979",
        "EPSG:4326",
        [1_699_955, 1_700_015, 1_699_865, 1_699_000, 1_699_955, 1_699_835],
        [399_955] * 6,
    )
    lngs, lats = projected[0], projected[1]
    payload = _elevations_request(
        [_sample_point(str(i), lng, lat) for i, (lng, lat) in enumerate(zip(lngs, lats))]
    )
    headers = {"X-API-Key": "test-api-key"}
    with make_client() as client:
        before = client.post("/elevations", headers=headers, json=payload)
        assert before.status_code == 200
    monkeypatch.setenv("MRDEM_SUPPLEMENT_PATHS", f"{first}{os.pathsep}{second}")
    with (
        patch.object(rasterio, "open", wraps=rasterio.open) as open_dataset,
        make_client() as client,
    ):
        assert client.get("/ready").status_code == 200
        after = client.post("/elevations", headers=headers, json=payload)
        assert after.status_code == 200
        assert open_dataset.call_count == 3
        old_points = before.json()["data"]["points"]
        new_points = after.json()["data"]["points"]
        assert new_points == [
            {"id": "0", "elevation_m": 50.0, "status": "ok"},
            old_points[1],
            {"id": "2", "elevation_m": None, "status": "nodata"},
            old_points[3],
            {"id": "4", "elevation_m": 50.0, "status": "ok"},
            {"id": "5", "elevation_m": 70.0, "status": "ok"},
        ]
        assert old_points[1] == {"id": "1", "elevation_m": 100.0, "status": "ok"}
        assert old_points[3]["status"] == "out_of_coverage"
    assert not app_module.dem._supplement_datasets


def test_primary_nodata_wins_over_supplements(
    make_client: Callable[..., TestClient], mrdem_source: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    supplement = mrdem_source.with_name("supplement.tif")
    _write_supplement_cog(mrdem_source, west=1_700_000, nodata_cols=7)
    _write_supplement_cog(supplement, west=1_700_000, nodata_cols=0)
    monkeypatch.setenv("MRDEM_SUPPLEMENT_PATHS", str(supplement))
    projected = transform("EPSG:3979", "EPSG:4326", [1_700_015], [399_955])
    with make_client() as client:
        response = client.post(
            "/elevations",
            headers={"X-API-Key": "test-api-key"},
            json=_elevations_request([_sample_point("station", projected[0][0], projected[1][0])]),
        )
        assert response.status_code == 200
        assert response.json()["data"]["points"] == [
            {"id": "station", "elevation_m": None, "status": "nodata"}
        ]


@pytest.mark.parametrize("missing", [True, False])
def test_ready_rejects_configured_missing_or_misaligned_supplement(
    make_client: Callable[..., TestClient],
    mrdem_source: Path,
    monkeypatch: pytest.MonkeyPatch,
    missing: bool,
) -> None:
    first = mrdem_source.with_name("first.tif")
    second = mrdem_source.with_name("second.tif")
    _write_supplement_cog(first, west=1_699_850)
    if not missing:
        _write_supplement_cog(second, west=1_699_855)
    monkeypatch.setenv("MRDEM_SUPPLEMENT_PATHS", f"{first}{os.pathsep}{second}")
    with make_client() as client:
        response = client.get("/ready")
        assert response.status_code == 503
        assert response.json()["checks"] == {"api_key": True, "dem": False}


def test_ready_rejects_legacy_grid(
    make_client: Callable[..., TestClient], mrdem_source: Path
) -> None:
    with rasterio.open(
        mrdem_source,
        "w",
        driver="COG",
        width=1,
        height=1,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_origin(-72, 47, 1 / 1200, 1 / 1200),
        nodata=-9999,
    ) as dst:
        dst.write(np.array([[100]], np.float32), 1)
    with make_client() as client:
        assert client.get("/ready").status_code == 503


@pytest.mark.parametrize("compression", ["LERC_ZSTD", "JPEG"])
def test_ready_rejects_unapproved_lossy_compression(
    make_client: Callable[..., TestClient], mrdem_source: Path, compression: str
) -> None:
    options = {"max_z_error": 20} if compression == "LERC_ZSTD" else {}
    dtype = "float32" if compression == "LERC_ZSTD" else "uint8"
    with rasterio.open(
        mrdem_source,
        "w",
        driver="COG",
        width=128,
        height=128,
        count=1,
        dtype=dtype,
        crs="EPSG:3979",
        transform=from_origin(1_700_000, 400_000, 30, 30),
        nodata=0,
        compress=compression,
        **options,
    ) as dst:
        dst.write(np.ones((128, 128), dtype=dtype), 1)
        dst.update_tags(MRDEM_MAX_COMPRESSION_ERROR_M="0.05")
    with make_client() as client:
        assert client.get("/ready").status_code == 503


@pytest.mark.parametrize(
    "path", ["https://example.invalid/dem.tif", "/vsicurl/https://example.invalid/dem.tif"]
)
def test_ready_rejects_remote_source_without_opening(
    make_client: Callable[..., TestClient], monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    monkeypatch.setattr(app_module.dem, "_DEM_PATH", path)
    monkeypatch.setattr(app_module.dem, "_dataset", None)
    with patch.object(rasterio, "open") as open_dataset, make_client() as client:
        assert client.get("/ready").status_code == 503
        open_dataset.assert_not_called()


def test_post_elevations_requires_api_key(make_client: Callable[..., TestClient]) -> None:
    request_payload = _elevations_request([_sample_point("point-0", -71.2080, 46.8139)])

    with (
        patch.object(app_module.dem, "_open_dataset", return_value=object()),
        patch.object(
            app_module.dem,
            "sample_points",
            return_value=[{"elevation_m": 123.45, "status": "ok"}],
        ) as sample_points,
        make_client() as client,
    ):
        unauthorized = client.post("/elevations", json=request_payload)
        authorized = client.post(
            "/elevations",
            headers={"X-API-Key": "test-api-key"},
            json=request_payload,
        )

    _ = _assert_error(unauthorized, "unauthorized", 401)
    assert authorized.status_code == 200
    payload = authorized.json()
    _assert_envelope(payload, total_points=1)
    assert payload["data"]["points"][0] == {
        "id": "point-0",
        "elevation_m": 123.45,
        "status": "ok",
    }
    assert sample_points.call_count == 1
    assert sample_points.call_args.args[0] == [(46.8139, -71.2080)]


def test_post_elevations_returns_not_ready_when_server_api_key_missing(
    make_client: Callable[..., TestClient],
) -> None:
    with (
        patch.object(app_module.dem, "_open_dataset", return_value=object()),
        make_client(api_key="") as client,
    ):
        response = client.post(
            "/elevations",
            headers={"X-API-Key": "any-key"},
            json=_elevations_request([_sample_point("point-0", -71.2080, 46.8139)]),
        )

    body = _assert_error(response, "not_ready", 503)
    assert body["error"]["message"] == "API key not configured"


def test_post_elevations_returns_not_ready_when_dem_read_fails_during_sampling(
    make_client: Callable[..., TestClient],
) -> None:
    with (
        patch.object(app_module.dem, "_open_dataset", return_value=object()),
        patch.object(
            app_module.dem,
            "sample_points",
            side_effect=RasterioIOError("tile missing"),
        ),
        make_client() as client,
    ):
        response = client.post(
            "/elevations",
            headers={"X-API-Key": "test-api-key"},
            json=_elevations_request([_sample_point("point-0", -71.2080, 46.8139)]),
        )

    body = _assert_error(response, "not_ready", 503)
    assert body["error"]["message"] == "DEM dataset not available"


def test_post_elevations_out_of_coverage_returns_200(
    make_client: Callable[..., TestClient],
) -> None:
    with (
        patch.object(app_module.dem, "_open_dataset", return_value=object()),
        patch.object(
            app_module.dem,
            "sample_points",
            return_value=[{"elevation_m": None, "status": "out_of_coverage"}],
        ),
        make_client() as client,
    ):
        response = client.post(
            "/elevations",
            headers={"X-API-Key": "test-api-key"},
            json=_elevations_request([_sample_point("point-0", -71.2080, 46.8139)]),
        )

    assert response.status_code == 200
    payload = response.json()
    _assert_envelope(payload, total_points=1)
    assert payload["data"]["points"][0] == {
        "id": "point-0",
        "elevation_m": None,
        "status": "out_of_coverage",
    }


def test_post_mixed_status_quality_and_coverage_ratio(
    make_client: Callable[..., TestClient],
) -> None:
    request_payload = _elevations_request(
        [
            _sample_point("point-0", -71.2080, 46.8139),
            _sample_point("point-1", -71.2050, 46.8145),
            _sample_point("point-2", -71.2000, 46.8150),
            _sample_point("point-3", -71.1990, 46.8160),
        ]
    )

    with (
        patch.object(app_module.dem, "_open_dataset", return_value=object()),
        patch.object(
            app_module.dem,
            "sample_points",
            return_value=[
                {"elevation_m": 150.0, "status": "ok"},
                {"elevation_m": 101.0, "status": "ok"},
                {"elevation_m": None, "status": "nodata"},
                {"elevation_m": None, "status": "out_of_coverage"},
            ],
        ),
        make_client() as client,
    ):
        response = client.post(
            "/elevations",
            headers={"X-API-Key": "test-api-key"},
            json=request_payload,
        )

    assert response.status_code == 200
    payload = response.json()
    _assert_envelope(payload, total_points=4)
    assert payload["data"]["points"] == [
        {"id": "point-0", "elevation_m": 150.0, "status": "ok"},
        {"id": "point-1", "elevation_m": 101.0, "status": "ok"},
        {"id": "point-2", "elevation_m": None, "status": "nodata"},
        {"id": "point-3", "elevation_m": None, "status": "out_of_coverage"},
    ]
    assert payload["quality"]["total"] == 4
    assert payload["quality"]["ok"] == 2
    assert payload["quality"]["nodata"] == 1
    assert payload["quality"]["out_of_coverage"] == 1
    assert payload["quality"]["coverage_ratio"] == pytest.approx(0.5)


def test_repeated_coordinates_with_different_ids_preserve_order(
    make_client: Callable[..., TestClient],
) -> None:
    request_payload = _elevations_request(
        [
            _sample_point("point-a", -71.2080, 46.8139),
            _sample_point("point-b", -71.2080, 46.8139),
        ]
    )

    with (
        patch.object(app_module.dem, "_open_dataset", return_value=object()),
        patch.object(
            app_module.dem,
            "sample_points",
            return_value=[
                {"elevation_m": 10.0, "status": "ok"},
                {"elevation_m": 10.0, "status": "ok"},
            ],
        ) as sample_points,
        make_client() as client,
    ):
        response = client.post(
            "/elevations",
            headers={"X-API-Key": "test-api-key"},
            json=request_payload,
        )

    assert response.status_code == 200
    payload = response.json()
    assert payload["data"]["points"] == [
        {"id": "point-a", "elevation_m": 10.0, "status": "ok"},
        {"id": "point-b", "elevation_m": 10.0, "status": "ok"},
    ]
    assert sample_points.call_args.args[0] == [
        (46.8139, -71.2080),
        (46.8139, -71.2080),
    ]


def test_removed_and_unsupported_elevation_routes_return_default_statuses(
    make_client: Callable[..., TestClient],
) -> None:
    with make_client() as client:
        get_elevation = client.get("/elevation")
        post_elevation = client.post(
            "/elevation",
            headers={"X-API-Key": "test-api-key"},
            json=_elevations_request([_sample_point("point-0", -71.2080, 46.8139)]),
        )
        get_elevations = client.get("/elevations")

    assert get_elevation.status_code == 404
    assert post_elevation.status_code == 404
    assert get_elevations.status_code == 405


def test_invalid_request_body_shapes_map_to_common_error_envelope(
    make_client: Callable[..., TestClient],
) -> None:
    invalid_payloads = [
        {},
        {"points": []},
        {"points": [{"coordinates": [-71.2080, 46.8139]}]},
        {"points": [{"id": "point-0"}]},
        {"points": [{"id": "", "coordinates": [-71.2080, 46.8139]}]},
        {"points": [{"id": "point-0", "coordinates": [-71.2080]}]},
        {"points": [{"id": "point-0", "coordinates": [-71.2080, 46.8139, 10.0]}]},
        {"points": [{"id": "point-0", "coordinates": [-71.2080, 95.0]}]},
        {
            "points": [
                _sample_point("duplicate", -71.2080, 46.8139),
                _sample_point("duplicate", -71.2050, 46.8145),
            ]
        },
        {"points": [dict(_sample_point("point-0", -71.2080, 46.8139), extra=True)]},
        {"points": [_sample_point("point-0", -71.2080, 46.8139)], "extra": True},
    ]

    with make_client() as client:
        for payload in invalid_payloads:
            response = client.post(
                "/elevations",
                headers={"X-API-Key": "test-api-key"},
                json=payload,
            )
            _ = _assert_error(response, "invalid_request", 400)


def test_large_point_batch_is_accepted_when_request_body_fits(
    make_client: Callable[..., TestClient],
) -> None:
    points = [
        _sample_point(f"point-{idx}", -71.2080 + idx * 1e-6, 46.8139 + idx * 1e-6)
        for idx in range(1500)
    ]

    with (
        patch.object(app_module.dem, "_open_dataset", return_value=object()),
        patch.object(
            app_module.dem,
            "sample_points",
            side_effect=lambda coords: [
                {"elevation_m": float(idx), "status": "ok"} for idx, _ in enumerate(coords)
            ],
        ) as sample_points,
        make_client() as client,
    ):
        response = client.post(
            "/elevations",
            headers={"X-API-Key": "test-api-key"},
            json=_elevations_request(points),
        )

    assert response.status_code == 200
    body = response.json()
    _assert_envelope(body, total_points=1500)
    assert body["quality"]["total"] == 1500
    assert body["quality"]["ok"] == 1500
    assert sample_points.call_count == 1


def test_request_body_larger_than_limit_returns_413(
    make_client: Callable[..., TestClient],
) -> None:
    oversized_payload = _elevations_request(
        [_sample_point("point-with-a-very-long-identifier", -71.2080, 46.8139)]
    )

    with make_client(max_request_body_bytes=64) as client:
        response = client.post(
            "/elevations",
            headers={"X-API-Key": "test-api-key"},
            json=oversized_payload,
        )

    body = _assert_error(response, "payload_too_large", 413)
    assert body["error"]["message"] == "Request body too large; max is 64 bytes"


def test_chunked_request_without_content_length_streams_to_route() -> None:
    payload = b'{"points":[{"id":"point-0","coordinates":[-71.208,46.8139]}]}'
    app = app_module.create_app(AppConfig(api_key="test-api-key", max_request_body_bytes=1_000_000))

    async def run_request() -> tuple[list[dict[str, object]], int]:
        messages = deque(
            [
                {"type": "http.request", "body": payload[:24], "more_body": True},
                {"type": "http.request", "body": payload[24:48], "more_body": True},
                {"type": "http.request", "body": payload[48:], "more_body": False},
            ]
        )
        sent: list[dict[str, object]] = []
        response_complete = asyncio.Event()

        async def receive() -> dict[str, object]:
            if messages:
                return messages.popleft()
            _ = await response_complete.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, object]) -> None:
            sent.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_complete.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/elevations",
            "raw_path": b"/elevations",
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/json"),
                (b"x-api-key", b"test-api-key"),
            ],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
        }

        with (
            patch.object(app_module.dem, "_open_dataset", return_value=object()),
            patch.object(
                app_module.dem,
                "sample_points",
                return_value=[{"elevation_m": 10.0, "status": "ok"}],
            ) as sample_points,
        ):
            await app(scope, receive, send)
        return sent, sample_points.call_count

    messages, sample_points_call_count = asyncio.run(run_request())
    start = next(message for message in messages if message["type"] == "http.response.start")
    body = b"".join(
        message.get("body", b"") for message in messages if message["type"] == "http.response.body"
    )
    payload_json = json.loads(body)

    assert start["status"] == 200
    assert sample_points_call_count == 1
    assert payload_json["quality"]["total"] == 1
    assert payload_json["data"]["points"] == [
        {"id": "point-0", "elevation_m": 10.0, "status": "ok"}
    ]


def test_chunked_request_body_larger_than_limit_returns_413() -> None:
    payload = (
        b'{"points":[{"id":"point-0","coordinates":[-71.208,46.8139]},'
        b'{"id":"point-1","coordinates":[-71.205,46.8145]}]}'
    )
    app = app_module.create_app(AppConfig(api_key="test-api-key", max_request_body_bytes=64))

    async def run_request() -> tuple[list[dict[str, object]], int, int, int]:
        messages = deque(
            [
                {"type": "http.request", "body": payload[:32], "more_body": True},
                {"type": "http.request", "body": payload[32:96], "more_body": True},
                {"type": "http.request", "body": payload[96:], "more_body": False},
            ]
        )
        sent: list[dict[str, object]] = []
        receive_calls = 0
        response_complete = asyncio.Event()

        async def receive() -> dict[str, object]:
            nonlocal receive_calls
            receive_calls += 1
            if messages:
                return messages.popleft()
            _ = await response_complete.wait()
            return {"type": "http.disconnect"}

        async def send(message: dict[str, object]) -> None:
            sent.append(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                response_complete.set()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/elevations",
            "raw_path": b"/elevations",
            "query_string": b"",
            "headers": [
                (b"host", b"testserver"),
                (b"content-type", b"application/json"),
                (b"x-api-key", b"test-api-key"),
            ],
            "client": ("testclient", 50000),
            "server": ("testserver", 80),
        }

        with (
            patch.object(app_module.dem, "_open_dataset", return_value=object()),
            patch.object(app_module.dem, "sample_points", return_value=[]) as sample_points,
        ):
            await app(scope, receive, send)
        return sent, receive_calls, sample_points.call_count, len(messages)

    messages, receive_calls, sample_points_call_count, remaining_messages = asyncio.run(
        run_request()
    )
    start = next(message for message in messages if message["type"] == "http.response.start")
    body = b"".join(
        message.get("body", b"") for message in messages if message["type"] == "http.response.body"
    )
    payload_json = json.loads(body)

    assert start["status"] == 413
    assert payload_json["error"]["code"] == "payload_too_large"
    assert payload_json["error"]["message"] == "Request body too large; max is 64 bytes"
    assert payload_json["request_id"]
    assert sample_points_call_count == 0
    assert receive_calls < 3
    assert remaining_messages > 0


def test_request_id_echo_and_generation(make_client: Callable[..., TestClient]) -> None:
    request_payload = _elevations_request([_sample_point("point-0", -71.2080, 46.8139)])

    with (
        patch.object(app_module.dem, "_open_dataset", return_value=object()),
        patch.object(
            app_module.dem,
            "sample_points",
            return_value=[{"elevation_m": 8.0, "status": "ok"}],
        ),
        make_client() as client,
    ):
        echoed = client.post(
            "/elevations",
            headers={"X-API-Key": "test-api-key", "X-Request-ID": "req-123"},
            json=request_payload,
        )
        generated = client.post(
            "/elevations",
            headers={"X-API-Key": "test-api-key"},
            json=request_payload,
        )

    assert echoed.status_code == 200
    assert generated.status_code == 200

    echoed_payload = echoed.json()
    generated_payload = generated.json()

    assert echoed.headers["x-request-id"] == "req-123"
    assert echoed_payload["source"]["request_id"] == "req-123"
    generated_request_id = generated_payload["source"]["request_id"]
    assert generated_request_id
    _ = uuid.UUID(generated_request_id)
    assert generated.headers["x-request-id"] == generated_request_id


def test_width_endpoint_removed_returns_404(make_client: Callable[..., TestClient]) -> None:
    with make_client() as client:
        response = client.post(
            "/width",
            headers={"X-API-Key": "test-api-key"},
            json=_elevations_request([_sample_point("point-0", -71.2080, 46.8139)]),
        )

    assert response.status_code == 404


def test_shutdown_closes_dem_dataset(make_client: Callable[..., TestClient]) -> None:
    with patch.object(app_module.dem, "close_dataset") as close_dataset:
        with make_client():
            close_dataset.assert_not_called()
        close_dataset.assert_called_once_with()
