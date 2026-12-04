import os
import threading
from collections.abc import Iterable, Iterator, Sequence
from typing import Literal, Protocol, TypedDict, cast

import numpy as np
import rasterio
from numpy.typing import NDArray
from rasterio.transform import Affine, rowcol
from rasterio.windows import Window

from .logging import get_logger

_DEM_PATH = os.getenv("DEM_PATH", "/data/mosaic/canada_elv.vrt")

# Windowed sampling groups pixels into buckets of this many rows and columns and reads the
# smallest rectangle covering each occupied bucket once.
_WINDOW_SIZE_PX = 128
# Below this many unique in-bounds coordinates, or when occupied buckets hold fewer than
# _MIN_POINTS_PER_WINDOW points on average, per-point sample() is as fast or faster.
# Measured with scripts/benchmark_sampling.py; see "Sampling performance" in the README.
_MIN_WINDOWED_POINTS = 32
_MIN_POINTS_PER_WINDOW = 2.0
_ROWCOL_CHUNK = 256


class SampleDataset(Protocol):
    bounds: Sequence[float]
    nodata: float | int | None

    def sample(
        self,
        coords: Iterable[tuple[float, float]],
    ) -> Iterator[Sequence[float | int]]: ...


class WindowedDataset(SampleDataset, Protocol):
    transform: Affine
    height: int
    width: int
    dtypes: Sequence[str]

    def read(self, indexes: int, *, window: Window) -> NDArray[np.generic]: ...

    def close(self) -> None: ...


_dataset: SampleDataset | None = None
_dataset_lock = threading.Lock()
logger = get_logger(__name__)


class SamplePointResult(TypedDict):
    elevation_m: float | None
    status: Literal["ok", "nodata", "out_of_coverage"]


def _open_dataset() -> SampleDataset:
    global _dataset
    dataset = _dataset
    if dataset is not None:
        return dataset
    with _dataset_lock:
        if _dataset is None:
            logger.info(
                "opening_dem_dataset",
                extra={
                    "event": "opening_dem_dataset",
                },
            )
            _dataset = cast(SampleDataset, rasterio.open(_DEM_PATH, thread_safe=True))
            logger.info(
                "dem_dataset_opened",
                extra={
                    "event": "dem_dataset_opened",
                },
            )
        return _dataset


def close_dataset() -> None:
    global _dataset
    with _dataset_lock:
        dataset = _dataset
        _dataset = None
    if dataset is not None:
        cast(WindowedDataset, dataset).close()
        logger.info(
            "dem_dataset_closed",
            extra={
                "event": "dem_dataset_closed",
            },
        )


def _in_bounds(
    bounds: Sequence[float],
    lat: float,
    lng: float,
) -> bool:
    left, bottom, right, top = bounds
    return left <= lng <= right and bottom <= lat <= top


def _sample_to_result(elev: float | None, nodata: bool) -> SamplePointResult:
    if nodata:
        return {
            "elevation_m": None,
            "status": "nodata",
        }
    return {
        "elevation_m": elev,
        "status": "ok",
    }


def _sample_value_to_tuple(
    raw_value: float,
    nodata_value: float | None,
) -> tuple[float | None, bool]:
    if nodata_value is not None and raw_value == nodata_value:
        return None, True
    return float(raw_value), False


def _sample_pointwise(
    ds: SampleDataset,
    coords: Sequence[tuple[float, float]],
) -> list[float]:
    return [sample[0] for sample in ds.sample([(lng, lat) for lat, lng in coords])]


def _pixel_indexes(
    ds: WindowedDataset,
    coords: Sequence[tuple[float, float]],
) -> tuple[NDArray[np.int64], NDArray[np.int64]]:
    rows: list[NDArray[np.int64]] = []
    cols: list[NDArray[np.int64]] = []
    # Same 256-coordinate chunks as rasterio.sample, so pixel indexes match it bit for bit.
    for start in range(0, len(coords), _ROWCOL_CHUNK):
        chunk = coords[start : start + _ROWCOL_CHUNK]
        chunk_rows, chunk_cols = rowcol(
            ds.transform,
            [lng for _, lng in chunk],
            [lat for lat, _ in chunk],
        )
        rows.append(np.asarray(chunk_rows, dtype=np.int64))
        cols.append(np.asarray(chunk_cols, dtype=np.int64))
    return np.concatenate(rows), np.concatenate(cols)


def _window_groups(
    ds: WindowedDataset,
    rows: NDArray[np.int64],
    cols: NDArray[np.int64],
) -> list[NDArray[np.intp]]:
    inside = np.flatnonzero((rows >= 0) & (rows < ds.height) & (cols >= 0) & (cols < ds.width))
    if not inside.size:
        return []
    buckets_per_row = ds.width // _WINDOW_SIZE_PX + 1
    keys = (rows[inside] // _WINDOW_SIZE_PX) * buckets_per_row + cols[inside] // _WINDOW_SIZE_PX
    order = np.argsort(keys, kind="stable")
    sorted_keys = keys[order]
    boundaries = np.flatnonzero(sorted_keys[1:] != sorted_keys[:-1]) + 1
    return np.split(inside[order], boundaries)


def _read_windows(
    ds: WindowedDataset,
    count: int,
    rows: NDArray[np.int64],
    cols: NDArray[np.int64],
    groups: list[NDArray[np.intp]],
) -> list[float]:
    # Pixels outside the raster get the same fill value rasterio.sample yields for them.
    values = np.full(count, ds.nodata or 0, dtype=ds.dtypes[0])
    for members in groups:
        member_rows = rows[members]
        member_cols = cols[members]
        row_off = int(member_rows.min())
        col_off = int(member_cols.min())
        window = Window.from_slices(
            (row_off, int(member_rows.max()) + 1),
            (col_off, int(member_cols.max()) + 1),
        )
        data = ds.read(1, window=window)
        values[members] = data[member_rows - row_off, member_cols - col_off]
    return [values[idx] for idx in range(count)]


def _sample_unique(
    ds: SampleDataset,
    coords: Sequence[tuple[float, float]],
) -> list[float]:
    if len(coords) < _MIN_WINDOWED_POINTS:
        return _sample_pointwise(ds, coords)
    windowed = cast(WindowedDataset, ds)
    rows, cols = _pixel_indexes(windowed, coords)
    groups = _window_groups(windowed, rows, cols)
    if len(coords) < _MIN_POINTS_PER_WINDOW * len(groups):
        return _sample_pointwise(ds, coords)
    return _read_windows(windowed, len(coords), rows, cols, groups)


def sample_points(
    points: Sequence[tuple[float, float]],
) -> list[SamplePointResult]:
    if not points:
        return []

    ds = _open_dataset()
    bounds = tuple(float(value) for value in ds.bounds)
    results: list[SamplePointResult | None] = [None] * len(points)
    grouped_indexes: dict[tuple[float, float], list[int]] = {}
    unique_in_bounds: list[tuple[float, float]] = []

    for idx, (lat, lng) in enumerate(points):
        if not _in_bounds(bounds, lat, lng):
            results[idx] = {
                "elevation_m": None,
                "status": "out_of_coverage",
            }
            continue

        rounded = (round(lat, 5), round(lng, 5))
        if rounded not in grouped_indexes:
            grouped_indexes[rounded] = []
            unique_in_bounds.append(rounded)
        grouped_indexes[rounded].append(idx)

    if unique_in_bounds:
        nodata_value = ds.nodata
        samples = _sample_unique(ds, unique_in_bounds)
        for rounded, sample in zip(unique_in_bounds, samples):
            elev, nodata = _sample_value_to_tuple(sample, nodata_value)
            sample_result = _sample_to_result(elev, nodata)
            for idx in grouped_indexes[rounded]:
                results[idx] = {
                    "elevation_m": sample_result["elevation_m"],
                    "status": sample_result["status"],
                }

    if any(result is None for result in results):
        raise RuntimeError("missing DEM sample result")
    return [result for result in results if result is not None]
