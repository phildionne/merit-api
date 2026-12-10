from pathlib import Path
from unittest.mock import patch

import numpy as np
import rasterio
from rasterio.transform import from_origin
from rasterio.warp import transform
from rasterio.windows import Window

from merit_api import dem

WEST, NORTH = 1_700_000, 400_000


def _point(row: int, col: int, offset: float = 0.5) -> tuple[float, float]:
    projected = transform(
        dem.MRDEM_CRS, "EPSG:4326", [WEST + (col + offset) * 30], [NORTH - (row + offset) * 30]
    )
    return projected[1][0], projected[0][0]


def test_sample_points_dedupes_pixels_and_preserves_order(tmp_path: Path) -> None:
    with rasterio.open(
        tmp_path / "dem.tif",
        "w+",
        driver="GTiff",
        width=8,
        height=8,
        count=1,
        dtype="float32",
        nodata=-32767,
        crs=dem.MRDEM_CRS,
        transform=from_origin(WEST, NORTH, 30, 30),
    ) as dataset:
        data = np.full((8, 8), 100, dtype=np.float32)
        data[1, 1] = 11
        data[4, 5] = 22
        dataset.write(data, 1)
        points = [_point(2, 2), _point(2, 2, 0.7), _point(5, 6)]
        with (
            patch.object(dem, "_open_dataset", return_value=dataset),
            patch.object(dataset, "read", wraps=dataset.read) as read,
        ):
            results = dem.sample_points(points)
        assert [call.kwargs["window"] for call in read.call_args_list] == [
            Window.from_slices((1, 4), (1, 4)),
            Window.from_slices((4, 7), (5, 8)),
        ]
        assert results == [
            {"elevation_m": 11.0, "status": "ok"},
            {"elevation_m": 11.0, "status": "ok"},
            {"elevation_m": 22.0, "status": "ok"},
        ]


def test_sample_points_uses_only_finite_valid_cells_and_clips_edges(tmp_path: Path) -> None:
    with rasterio.open(
        tmp_path / "dem.tif",
        "w+",
        driver="GTiff",
        width=6,
        height=6,
        count=1,
        dtype="float32",
        nodata=-32767,
        crs=dem.MRDEM_CRS,
        transform=from_origin(WEST, NORTH, 30, 30),
    ) as dataset:
        data = np.full((6, 6), -32767, dtype=np.float32)
        data[0, 1] = np.nan
        data[1, 0] = -5
        data[0, 5] = -100
        dataset.write(data, 1)
        with patch.object(dem, "_open_dataset", return_value=dataset):
            results = dem.sample_points([_point(0, 0), _point(3, 3), _point(-1, 0)])
        assert results == [
            {"elevation_m": -5.0, "status": "ok"},
            {"elevation_m": None, "status": "nodata"},
            {"elevation_m": None, "status": "out_of_coverage"},
        ]
