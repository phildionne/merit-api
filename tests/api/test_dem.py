from unittest.mock import patch

import numpy as np
from affine import Affine
from numpy.typing import NDArray
from rasterio.transform import from_origin
from rasterio.windows import Window

from merit_api import dem


class FakeDataset:
    bounds: tuple[float, float, float, float]
    nodata: float
    transform: Affine
    _sample_values: list[list[float]]
    width: int = 432000
    height: int = 216000
    dtypes: tuple[str] = ("float64",)

    def __init__(self, sample_values: list[list[float]], *, nodata: float = -9999.0) -> None:
        self.bounds = (-180.0, -90.0, 180.0, 90.0)
        self.transform = from_origin(-180.0, 90.0, 1 / 1200, 1 / 1200)
        self.nodata = nodata
        self._sample_values = sample_values
        self.read_calls: list[Window] = []

    def read(self, band: int, *, window: Window) -> NDArray[np.float64]:
        assert band == 1
        self.read_calls.append(window)
        return np.array([self._sample_values[len(self.read_calls) - 1]])


def test_sample_points_dedupes_pixels_and_preserves_order() -> None:
    dataset = FakeDataset([[11.0], [22.0]])
    points = [
        (45.123454, -71.123454),
        (45.123495, -71.123495),
        (45.9996, -71.9996),
    ]

    with patch.object(dem, "_open_dataset", return_value=dataset):
        results = dem.sample_points(points)

    assert dataset.read_calls == [
        Window.from_slices((53851, 53852), (130651, 130652)),
        Window.from_slices((52800, 52801), (129600, 129601)),
    ]
    assert results == [
        {"elevation_m": 11.0, "status": "ok"},
        {"elevation_m": 11.0, "status": "ok"},
        {"elevation_m": 22.0, "status": "ok"},
    ]


def test_sample_points_skips_out_of_coverage_and_preserves_nodata() -> None:
    dataset = FakeDataset([[-9999.0]])
    points = [
        (95.0, 0.0),
        (44.9996, -70.9996),
    ]

    with patch.object(dem, "_open_dataset", return_value=dataset):
        results = dem.sample_points(points)

    assert dataset.read_calls == [Window.from_slices((54000, 54001), (130800, 130801))]
    assert results == [
        {"elevation_m": None, "status": "out_of_coverage"},
        {"elevation_m": None, "status": "nodata"},
    ]
