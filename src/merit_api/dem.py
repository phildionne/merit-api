import os
import threading
from collections.abc import Sequence
from typing import Literal, TypedDict

import numpy as np
import rasterio
from numpy.typing import NDArray
from rasterio.errors import RasterioIOError
from rasterio.io import DatasetReader
from rasterio.transform import rowcol
from rasterio.windows import Window

from .logging import get_logger

_DEM_PATH = os.getenv("DEM_PATH", "/data/mosaic/canada_elv.vrt")

# Windowed sampling groups pixels into buckets of this many rows and columns and reads the
# smallest rectangle covering each occupied bucket once.
_WINDOW_SIZE_PX = 128
# Below this many unique in-bounds pixels, or when occupied buckets hold fewer than
# _MIN_POINTS_PER_WINDOW points on average, per-point sample() is as fast or faster.
# Measured with scripts/benchmark_sampling.py; see "Sampling performance" in the README.
_MIN_WINDOWED_POINTS = 32
_MIN_POINTS_PER_WINDOW = 2.0
_ROWCOL_CHUNK = 256


_dataset: DatasetReader | None = None
_dataset_lock = threading.Lock()
logger = get_logger(__name__)


class SamplePointResult(TypedDict):
    elevation_m: float | None
    status: Literal["ok", "nodata", "out_of_coverage"]


def _validate_sources(dataset: DatasetReader) -> None:
    if dataset.driver != "VRT":
        return
    sources = [path for path in dataset.files if path != dataset.name]
    if not sources:
        raise RasterioIOError("DEM VRT has no sources")
    window = Window.from_slices((0, 1), (0, 1))
    for path in sources:
        with rasterio.open(path) as source:
            if source.count < 1:
                raise RasterioIOError(f"DEM source has no raster bands: {path}")
            _ = source.read(1, window=window)


def _open_dataset() -> DatasetReader:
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
            dataset = rasterio.open(_DEM_PATH, thread_safe=True)
            try:
                _validate_sources(dataset)
            except Exception:
                dataset.close()
                raise
            _dataset = dataset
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
        dataset.close()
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
    ds: DatasetReader,
    rows: NDArray[np.int64],
    cols: NDArray[np.int64],
) -> list[float]:
    values = np.full(len(rows), ds.nodata or 0, dtype=ds.dtypes[0])
    height, width = ds.height, ds.width
    for idx, (row, col) in enumerate(zip(rows, cols)):
        if 0 <= row < height and 0 <= col < width:
            window = Window.from_slices((int(row), int(row) + 1), (int(col), int(col) + 1))
            values[idx] = ds.read(1, window=window)[0, 0]
    return list(values)


def _pixel_indexes(
    ds: DatasetReader,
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


def _group_pixels(
    ds: DatasetReader,
    coords: Sequence[tuple[float, float]],
) -> dict[tuple[int, int], list[int]]:
    rows, cols = _pixel_indexes(ds, coords)
    groups: dict[tuple[int, int], list[int]] = {}
    for idx, (row, col) in enumerate(zip(rows, cols)):
        groups.setdefault((int(row), int(col)), []).append(idx)
    return groups


def _window_groups(
    ds: DatasetReader,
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
    ds: DatasetReader,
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
    ds: DatasetReader,
    rows: NDArray[np.int64],
    cols: NDArray[np.int64],
) -> list[float]:
    if len(rows) < _MIN_WINDOWED_POINTS:
        return _sample_pointwise(ds, rows, cols)
    groups = _window_groups(ds, rows, cols)
    if sum(len(group) for group in groups) < _MIN_POINTS_PER_WINDOW * len(groups):
        return _sample_pointwise(ds, rows, cols)
    return _read_windows(ds, len(rows), rows, cols, groups)


def sample_points(
    points: Sequence[tuple[float, float]],
) -> list[SamplePointResult]:
    if not points:
        return []

    ds = _open_dataset()
    bounds = tuple(float(value) for value in ds.bounds)
    results: list[SamplePointResult | None] = [None] * len(points)
    in_bounds_indexes: list[int] = []
    in_bounds_coords: list[tuple[float, float]] = []

    for idx, (lat, lng) in enumerate(points):
        if not _in_bounds(bounds, lat, lng):
            results[idx] = {
                "elevation_m": None,
                "status": "out_of_coverage",
            }
            continue

        in_bounds_indexes.append(idx)
        in_bounds_coords.append((lat, lng))

    if in_bounds_coords:
        grouped_indexes = _group_pixels(ds, in_bounds_coords)
        rows, cols = np.asarray(list(grouped_indexes), dtype=np.int64).T
        nodata_value = ds.nodata
        samples = _sample_unique(ds, rows, cols)
        for indexes, sample in zip(grouped_indexes.values(), samples):
            elev, nodata = _sample_value_to_tuple(sample, nodata_value)
            sample_result = _sample_to_result(elev, nodata)
            for idx in indexes:
                results[in_bounds_indexes[idx]] = {
                    "elevation_m": sample_result["elevation_m"],
                    "status": sample_result["status"],
                }

    if any(result is None for result in results):
        raise RuntimeError("missing DEM sample result")
    return [result for result in results if result is not None]
