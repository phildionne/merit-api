import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import rasterio
from pydantic import ValidationError
from rasterio.warp import transform_bounds

from merit_api import dem
from merit_api.profile import build_quality
from scripts import summarize_coverage_quality as summary_module

type WritePayloadFn = Callable[[dict[str, object]], Path]


@pytest.fixture
def write_payload(tmp_path: Path) -> WritePayloadFn:
    def _write_payload(payload: dict[str, object]) -> Path:
        path = tmp_path / "payload.json"
        _ = path.write_text(json.dumps(payload))
        return path

    return _write_payload


def _sample_point(point_id: str, lng: float, lat: float) -> dict[str, object]:
    return {"id": point_id, "coordinates": [lng, lat]}


def test_rejects_missing_points_array(write_payload: WritePayloadFn) -> None:
    input_path = write_payload({})

    with pytest.raises(ValidationError, match="Field required"):
        _ = summary_module._load_request_points(input_path)


def test_rejects_out_of_range_coordinates(write_payload: WritePayloadFn) -> None:
    input_path = write_payload({"points": [_sample_point("point-0", -71.2, 95.0)]})

    with pytest.raises(ValidationError, match="Latitude must be between -90 and 90"):
        _ = summary_module._load_request_points(input_path)


def test_build_summary_aggregates_statuses_for_exact_request_points(
    write_payload: WritePayloadFn,
) -> None:
    input_path = write_payload(
        {
            "points": [
                _sample_point("point-0", -71.2, 46.8),
                _sample_point("point-1", -71.19, 46.81),
            ]
        }
    )
    fake_dataset = SimpleNamespace(
        name="/tmp/fake-dem.tif",
        crs=rasterio.crs.CRS.from_epsg(3979),
        bounds=transform_bounds("EPSG:4326", "EPSG:3979", -72, 46, -70, 48),
    )

    with (
        patch.object(dem, "_open_dataset", return_value=fake_dataset),
        patch.object(
            dem,
            "sample_points",
            return_value=[
                {"elevation_m": 10.0, "status": "ok"},
                {"elevation_m": None, "status": "nodata"},
            ],
        ) as sample_points,
    ):
        summary = summary_module.build_summary(input_path)

    assert summary.point_count == 2
    assert summary.points_within_dem_bounds is True
    assert summary.dem_bounds["left"] < -71.2 < summary.dem_bounds["right"]
    assert summary.to_dict()["bounds_crs"] == "EPSG:4326"
    assert summary.quality["total"] == 2
    assert summary.quality["ok"] == 1
    assert summary.quality["nodata"] == 1
    assert summary.quality["out_of_coverage"] == 0
    assert summary.quality["coverage_ratio"] == pytest.approx(0.5)
    assert sample_points.call_args.args[0] == [(46.8, -71.2), (46.81, -71.19)]


def test_quality_matches_api_helper_output(write_payload: WritePayloadFn) -> None:
    statuses = ["ok", "ok", "nodata", "out_of_coverage"]
    expected = build_quality(statuses)
    input_path = write_payload(
        {
            "points": [
                _sample_point("point-0", -71.2, 46.8),
                _sample_point("point-1", -71.19, 46.81),
                _sample_point("point-2", -71.18, 46.82),
                _sample_point("point-3", -71.17, 46.83),
            ]
        }
    )
    fake_dataset = SimpleNamespace(
        name="/tmp/fake-dem.tif",
        crs="EPSG:4326",
        bounds=(-180, -90, 180, 90),
    )

    with (
        patch.object(dem, "_open_dataset", return_value=fake_dataset),
        patch.object(
            dem,
            "sample_points",
            side_effect=[[{"elevation_m": None, "status": status} for status in statuses]],
        ),
    ):
        summary = summary_module.build_summary(input_path)

    assert summary.quality == expected
    assert summary.points_within_dem_bounds is False


def test_build_summary_preserves_duplicate_coordinate_points_as_requested(
    write_payload: WritePayloadFn,
) -> None:
    input_path = write_payload(
        {
            "points": [
                _sample_point("point-a", -71.2, 46.8),
                _sample_point("point-b", -71.2, 46.8),
            ]
        }
    )
    fake_dataset = SimpleNamespace(
        name="/tmp/fake-dem.tif",
        crs="EPSG:4326",
        bounds=(-180, -90, 180, 90),
    )

    with (
        patch.object(dem, "_open_dataset", return_value=fake_dataset),
        patch.object(
            dem,
            "sample_points",
            return_value=[
                {"elevation_m": 10.0, "status": "ok"},
                {"elevation_m": 10.0, "status": "ok"},
            ],
        ) as sample_points,
    ):
        summary = summary_module.build_summary(input_path)

    assert sample_points.call_count == 1
    assert summary.quality["total"] == 2
    assert summary.quality["ok"] == 2
