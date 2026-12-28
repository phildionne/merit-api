import math
import os
import threading
import time
from collections.abc import Sequence
from pathlib import Path
from typing import Literal, TypedDict

import numpy as np
import rasterio
from numpy.typing import NDArray
from rasterio.errors import RasterioIOError
from rasterio.io import DatasetReader
from rasterio.transform import rowcol
from rasterio.warp import transform
from rasterio.windows import Window

from .logging import get_logger
from .models import MRDEM_MAX_COMPRESSION_ERROR_M
from .remote import REQUEST_TIMEOUT_S, ObjectVersion, RangeSource, RemoteReadError

_DEM_PATH = os.getenv("MRDEM_PATH", "/data/mrdem/quebec-dtm.tif")
MRDEM_CRS = rasterio.crs.CRS.from_epsg(3979)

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
_remote: RangeSource | None = None
logger = get_logger(__name__)


class SamplePointResult(TypedDict):
    elevation_m: float | None
    status: Literal["ok", "nodata", "out_of_coverage"]


def validate_grid(dataset: DatasetReader) -> None:
    if (
        dataset.driver != "GTiff"
        or dataset.crs != MRDEM_CRS
        or dataset.count != 1
        or dataset.nodata is None
        or dataset.transform.a != 30
        or dataset.transform.e != -30
        or dataset.transform.b != 0
        or dataset.transform.d != 0
    ):
        raise RasterioIOError("Expected a single-band 30 m MRDEM DTM (EPSG:3979)")


def validate_source(dataset: DatasetReader, *, probe: bool = True) -> None:
    validate_grid(dataset)
    structure = dataset.tags(ns="IMAGE_STRUCTURE")
    if structure.get("LAYOUT") != "COG":
        raise RasterioIOError("Expected an MRDEM Cloud Optimized GeoTIFF")
    compression = structure.get("COMPRESSION", "NONE")
    if compression.startswith("LERC"):
        try:
            error = float(structure["MAX_Z_ERROR"])
        except (KeyError, ValueError) as exc:
            raise RasterioIOError("MRDEM LERC COG lacks an encoder error bound") from exc
        if (
            not math.isfinite(error)
            or not 0 <= error <= 0.0499
            or dataset.tags().get("MRDEM_MAX_COMPRESSION_ERROR_M")
            != str(MRDEM_MAX_COMPRESSION_ERROR_M)
        ):
            raise RasterioIOError("MRDEM LERC COG exceeds the approved compression error bound")
    elif compression not in {"NONE", "LZW", "DEFLATE", "ZSTD", "PACKBITS", "LZMA"}:
        raise RasterioIOError("MRDEM COG has an unapproved compression codec")
    if (
        dataset.dtypes[0] != "float32"
        or dataset.tags(bidx=1, ns="IMAGE_STRUCTURE").get("NBITS", "32") != "32"
    ):
        raise RasterioIOError("Expected MRDEM Float32 storage without bit truncation")
    if probe:
        _ = dataset.read(1, window=Window.from_slices((0, 1), (0, 1)))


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
            if not Path(_DEM_PATH).is_file():
                raise RasterioIOError("MRDEM path must be a local raster file")
            dataset = rasterio.open(_DEM_PATH, thread_safe=True)
            try:
                validate_source(dataset)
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
    global _dataset, _remote
    with _dataset_lock:
        dataset = _dataset
        _dataset = None
        if _remote is not None:
            _remote.shutdown()
            _remote = None
    if dataset is not None:
        dataset.close()
        logger.info(
            "dem_dataset_closed",
            extra={
                "event": "dem_dataset_closed",
            },
        )


def _sample_pointwise(
    ds: DatasetReader,
    rows: NDArray[np.int64],
    cols: NDArray[np.int64],
) -> list[float]:
    inside = np.flatnonzero((rows >= 0) & (rows < ds.height) & (cols >= 0) & (cols < ds.width))
    return _read_windows(ds, len(rows), rows, cols, [inside[i : i + 1] for i in range(len(inside))])


def _pixel_indexes(
    ds: DatasetReader,
    coords: Sequence[tuple[float, float]],
) -> tuple[NDArray[np.int64], NDArray[np.int64]]:
    rows: list[NDArray[np.int64]] = []
    cols: list[NDArray[np.int64]] = []
    left, bottom, right, top = ds.bounds
    for start in range(0, len(coords), _ROWCOL_CHUNK):
        chunk = coords[start : start + _ROWCOL_CHUNK]
        projected = transform(
            "EPSG:4326",
            ds.crs,
            [lng for _, lng in chunk],
            [lat for lat, _ in chunk],
        )
        xs, ys = np.asarray(projected[0]), np.asarray(projected[1])
        valid = (xs >= left) & (xs < right) & (ys > bottom) & (ys <= top)
        chunk_rows, chunk_cols = rowcol(
            ds.transform,
            np.where(valid, xs, 0),
            np.where(valid, ys, 0),
        )
        rows.append(np.where(valid, chunk_rows, -1).astype(np.int64))
        cols.append(np.where(valid, chunk_cols, -1).astype(np.int64))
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
    block_shape: tuple[int, int] | None = None,
) -> list[NDArray[np.intp]]:
    inside = np.flatnonzero((rows >= 0) & (rows < ds.height) & (cols >= 0) & (cols < ds.width))
    if not inside.size:
        return []
    height, width = block_shape or (_WINDOW_SIZE_PX, _WINDOW_SIZE_PX)
    buckets_per_row = (ds.width + width - 1) // width
    keys = (rows[inside] // height) * buckets_per_row + cols[inside] // width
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
    values = np.full(count, np.inf)
    for members in groups:
        member_rows = rows[members]
        member_cols = cols[members]
        row_off = max(0, int(member_rows.min()) - 1)
        col_off = max(0, int(member_cols.min()) - 1)
        row_stop = min(ds.height, int(member_rows.max()) + 2)
        col_stop = min(ds.width, int(member_cols.max()) + 2)
        window = Window.from_slices(
            (row_off, row_stop),
            (col_off, col_stop),
        )
        data = ds.read(1, window=window, masked=True).astype(np.float64).filled(np.inf)
        data[~np.isfinite(data)] = np.inf
        padded = np.pad(data, 1, constant_values=np.inf)
        neighborhoods = np.lib.stride_tricks.sliding_window_view(padded, (3, 3))
        values[members] = neighborhoods[member_rows - row_off, member_cols - col_off].min(
            axis=(1, 2)
        )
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
    return _sample(_open_dataset(), points)


def _sample(
    ds: DatasetReader, points: Sequence[tuple[float, float]], *, block_aligned: bool = False
) -> list[SamplePointResult]:
    results: list[SamplePointResult] = [
        {"elevation_m": None, "status": "out_of_coverage"} for _ in points
    ]
    grouped_indexes = _group_pixels(ds, points)
    rows, cols = np.asarray(list(grouped_indexes), dtype=np.int64).T
    if block_aligned:
        groups = _window_groups(ds, rows, cols, ds.block_shapes[0])
        samples = _read_windows(ds, len(rows), rows, cols, groups)
    else:
        samples = _sample_unique(ds, rows, cols)
    for (row, col), indexes, sample in zip(grouped_indexes, grouped_indexes.values(), samples):
        if not (0 <= row < ds.height and 0 <= col < ds.width):
            continue
        for idx in indexes:
            results[idx] = (
                {"elevation_m": float(sample), "status": "ok"}
                if np.isfinite(sample)
                else {"elevation_m": None, "status": "nodata"}
            )
    return results


def _sample_remote(
    points: Sequence[tuple[float, float]],
) -> tuple[list[SamplePointResult], ObjectVersion]:
    global _remote
    deadline = time.monotonic() + REQUEST_TIMEOUT_S
    if not _dataset_lock.acquire(timeout=REQUEST_TIMEOUT_S):
        raise RemoteReadError("MRDEM reader is busy")
    try:
        if _remote is None:
            _remote = RangeSource(_DEM_PATH)
        source = _remote
        try:
            with source.request(deadline):
                version = source.head()
                source.pin(version)
                with (
                    rasterio.Env(
                        GDAL_CACHEMAX=128 * 1024**2,
                        GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
                        GDAL_NUM_THREADS="1",
                    ),
                    rasterio.open("mrdem.tif", driver="GTiff", opener=source.open) as dataset,
                ):
                    validate_source(dataset, probe=False)
                    results = _sample(dataset, points, block_aligned=True) if points else []
            return results, version
        except RasterioIOError as exc:
            source.close()
            logger.warning(
                "dem_remote_read_failed",
                extra={
                    "event": "dem_remote_read_failed",
                    "failure": str(source.error or exc),
                },
            )
            raise
        finally:
            logger.info(
                "dem_remote_read",
                extra={
                    "event": "dem_remote_read",
                    "source_bytes_read": source.bytes_read,
                    "source_range_count": source.range_count,
                },
            )
    finally:
        _dataset_lock.release()


def sample_with_source(
    points: Sequence[tuple[float, float]],
) -> tuple[list[SamplePointResult], ObjectVersion | None]:
    if "://" in _DEM_PATH:
        return _sample_remote(points)
    return sample_points(points), None


def check_source() -> None:
    if "://" in _DEM_PATH:
        _ = _sample_remote(())
    else:
        _ = _open_dataset()
