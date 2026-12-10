import random
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import rasterio
from rasterio.io import DatasetReader
from rasterio.transform import from_origin
from rasterio.warp import transform

from merit_api import dem

PIXEL = 0.01
WEST, NORTH = -72.0, 47.0
WIDTH, HEIGHT = 400, 300
NODATA = -9999.0


def _write_dem(path: Path, *, nodata: float | None = NODATA, dtype: str = "float32") -> Path:
    data = (np.arange(WIDTH * HEIGHT, dtype=np.float64).reshape(HEIGHT, WIDTH) / 7.0).astype(dtype)
    if nodata is not None:
        data[10:20, 30:60] = nodata
        data[200:260, 128:130] = nodata
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=WIDTH,
        height=HEIGHT,
        count=1,
        dtype=dtype,
        crs="EPSG:4326",
        transform=from_origin(WEST, NORTH, PIXEL, PIXEL),
        nodata=nodata,
        tiled=True,
        blockxsize=64,
        blockysize=64,
    ) as dst:
        dst.write(data, 1)
    return path


@pytest.fixture
def dataset(tmp_path: Path) -> Iterator[DatasetReader]:
    with rasterio.open(_write_dem(tmp_path / "dem.tif"), thread_safe=True) as ds:
        yield ds


def _clustered(rng: random.Random, count: int) -> list[tuple[float, float]]:
    return [(rng.uniform(45.5, 45.7), rng.uniform(-71.9, -71.6)) for _ in range(count)]


def _scattered(rng: random.Random, count: int) -> list[tuple[float, float]]:
    south, east = NORTH - HEIGHT * PIXEL, WEST + WIDTH * PIXEL
    return [(rng.uniform(south, NORTH), rng.uniform(WEST, east)) for _ in range(count)]


def _edges() -> list[tuple[float, float]]:
    south, east = NORTH - HEIGHT * PIXEL, WEST + WIDTH * PIXEL
    points: list[tuple[float, float]] = []
    for lat in (NORTH, south, 46.0, NORTH - 1e-9, south + 1e-9, NORTH - 128 * PIXEL):
        for lng in (WEST, east, -70.0, east - 1e-9, WEST + 1e-9, WEST + 128 * PIXEL):
            points.append((lat, lng))
    return points


def _nodata() -> list[tuple[float, float]]:
    return [
        (NORTH - (row + 0.5) * PIXEL, WEST + (col + 0.5) * PIXEL)
        for row, col in ((10, 30), (19, 59), (15, 45), (200, 128), (259, 129), (21, 61))
    ]


def _sample_windowed(
    ds: DatasetReader,
    coords: list[tuple[float, float]],
) -> list[float]:
    rows, cols = dem._pixel_indexes(ds, coords)
    return dem._read_windows(ds, len(coords), rows, cols, dem._window_groups(ds, rows, cols))


def _reference(ds: DatasetReader, coords: list[tuple[float, float]]) -> list[float]:
    data = ds.read(1, masked=True).astype(np.float64).filled(np.inf)
    data[~np.isfinite(data)] = np.inf
    projected = transform(
        "EPSG:4326", ds.crs, [lng for _, lng in coords], [lat for lat, _ in coords]
    )
    xs, ys = projected[0], projected[1]
    results: list[float] = []
    for x, y in zip(xs, ys):
        row, col = ds.index(x, y)
        if 0 <= row < ds.height and 0 <= col < ds.width:
            results.append(float(data[max(0, row - 1) : row + 2, max(0, col - 1) : col + 2].min()))
        else:
            results.append(float("inf"))
    return results


@pytest.mark.parametrize(
    "points",
    [
        pytest.param(_clustered(random.Random(1), 500), id="clustered"),
        pytest.param(_scattered(random.Random(2), 500), id="scattered"),
        pytest.param(_edges(), id="edge"),
        pytest.param(_nodata(), id="nodata"),
    ],
)
def test_windowed_matches_pointwise_sampling(
    dataset: DatasetReader,
    points: list[tuple[float, float]],
) -> None:
    rows, cols = dem._pixel_indexes(dataset, points)
    reference = _reference(dataset, points)
    pointwise = dem._sample_pointwise(dataset, rows, cols)
    windowed = _sample_windowed(dataset, points)

    assert len(windowed) == len(points)
    assert [type(value) for value in windowed] == [type(value) for value in pointwise]
    np.testing.assert_array_equal(np.array(pointwise), np.array(reference))
    np.testing.assert_array_equal(np.array(windowed), np.array(reference))


@pytest.mark.parametrize(("nodata", "dtype"), [(None, "float32"), (NODATA, "int32")])
def test_windowed_matches_pointwise_for_other_nodata_and_dtypes(
    tmp_path: Path,
    nodata: float | None,
    dtype: str,
) -> None:
    coords = _edges() + _nodata() + _clustered(random.Random(3), 100)
    with rasterio.open(_write_dem(tmp_path / "dem.tif", nodata=nodata, dtype=dtype)) as ds:
        rows, cols = dem._pixel_indexes(ds, coords)
        reference = _reference(ds, coords)
        pointwise = dem._sample_pointwise(ds, rows, cols)
        windowed = _sample_windowed(ds, coords)

    np.testing.assert_array_equal(np.array(pointwise), np.array(reference))
    np.testing.assert_array_equal(np.array(windowed), np.array(reference))


def test_windowed_reads_once_per_occupied_window(dataset: DatasetReader) -> None:
    coords = _clustered(random.Random(4), 300)
    rows, cols = dem._pixel_indexes(dataset, coords)
    windows = dem._window_groups(dataset, rows, cols)

    with patch.object(dataset, "read", wraps=dataset.read) as read:
        _ = _sample_windowed(dataset, coords)

    assert read.call_count == len(windows) < len(coords)


def _sample_with_policy(
    dataset: DatasetReader,
    points: list[tuple[float, float]],
    *,
    windowed: bool,
) -> list[dem.SamplePointResult]:
    min_points = 0 if windowed else 10**9
    with (
        patch.object(dem, "_open_dataset", return_value=dataset),
        patch.object(dem, "_MIN_WINDOWED_POINTS", min_points),
        patch.object(dem, "_MIN_POINTS_PER_WINDOW", 0.0),
    ):
        return dem.sample_points(points)


def test_sample_points_paths_agree_with_duplicates_nodata_and_out_of_coverage(
    dataset: DatasetReader,
) -> None:
    rng = random.Random(5)
    base = _clustered(rng, 200) + _scattered(rng, 50) + _edges() + _nodata()
    duplicates = [base[0], (base[0][0] + 1e-7, base[0][1] - 1e-7), base[3], base[-1]]
    outside = [(48.0, -71.0), (46.0, -73.0), (NORTH + 1e-6, WEST)]
    points = duplicates + base + outside + duplicates
    rng.shuffle(points)

    pointwise = _sample_with_policy(dataset, points, windowed=False)
    windowed = _sample_with_policy(dataset, points, windowed=True)

    assert windowed == pointwise
    statuses = {result["status"] for result in windowed}
    assert statuses == {"ok", "nodata", "out_of_coverage"}


@pytest.mark.parametrize("windowed", [False, True])
def test_sample_points_uses_original_pixels_and_reads_each_pixel_once(
    dataset: DatasetReader,
    windowed: bool,
) -> None:
    boundary = WEST + 2 * PIXEL
    points = [
        (NORTH - PIXEL / 2, boundary - 1e-6),
        (NORTH - PIXEL / 2, boundary + 1e-6),
        (NORTH - PIXEL / 2, boundary + PIXEL / 2),
        (NORTH - PIXEL / 2, boundary - 1e-6),
    ]
    expected = [{"elevation_m": sample, "status": "ok"} for sample in _reference(dataset, points)]
    assert expected[0] != expected[1]
    assert expected[1] == expected[2]
    assert expected[0] == expected[3]

    with patch.object(dataset, "read", wraps=dataset.read) as read:
        results = _sample_with_policy(dataset, points, windowed=windowed)

    assert results == expected
    assert read.call_count == (1 if windowed else 2)


def test_sample_points_uses_pointwise_path_for_small_and_sparse_batches(
    dataset: DatasetReader,
) -> None:
    small = _clustered(random.Random(6), dem._MIN_WINDOWED_POINTS - 1)
    sparse = [
        (NORTH - (row * 10 + 0.5) * PIXEL, WEST + (col * 10 + 0.5) * PIXEL)
        for row in range(5)
        for col in range(10)
    ]
    dense = _clustered(random.Random(7), 200)

    with (
        patch.object(dem, "_open_dataset", return_value=dataset),
        patch.object(dem, "_WINDOW_SIZE_PX", 8),
        patch.object(dem, "_sample_pointwise", wraps=dem._sample_pointwise) as pointwise,
    ):
        _ = dem.sample_points(small)
        _ = dem.sample_points(sparse)
        assert pointwise.call_count == 2
        _ = dem.sample_points(dense)
        assert pointwise.call_count == 2


def test_parallel_batches_match_serial_reference(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from rasterio.shutil import copy

    source = tmp_path / "source.tif"
    projected = tmp_path / "dem.tif"
    _ = _write_dem(source)
    with rasterio.open(source, "r+") as ds:
        ds.crs = dem.MRDEM_CRS
        ds.transform = from_origin(1_600_000, 500_000, 30, 30)
    copy(source, projected, driver="COG")
    monkeypatch.setattr(dem, "_DEM_PATH", str(projected))
    monkeypatch.setattr(dem, "_dataset", None)
    rng = random.Random(8)
    batches: list[list[tuple[float, float]]] = []
    with rasterio.open(projected) as ds:
        for _ in range(16):
            xs = [rng.uniform(ds.bounds.left, ds.bounds.right) for _ in range(250)]
            ys = [rng.uniform(ds.bounds.bottom, ds.bounds.top) for _ in range(250)]
            geographic = transform(ds.crs, "EPSG:4326", xs, ys)
            batches.append(list(zip(geographic[1], geographic[0])))
    try:
        serial = [dem.sample_points(batch) for batch in batches]
        dem.close_dataset()

        with ThreadPoolExecutor(max_workers=8) as pool:
            parallel = list(pool.map(dem.sample_points, batches))
    finally:
        dem.close_dataset()

    assert parallel == serial


def test_open_dataset_opens_once_under_concurrency_and_closes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(dem, "_dataset", None)
    path = tmp_path / "dem.tif"
    path.touch()
    monkeypatch.setattr(dem, "_DEM_PATH", str(path))
    opened: list[dict[str, object]] = []

    class FakeReader:
        def __init__(self) -> None:
            self.closed: bool = False
            self.driver: str = "GTiff"

        def close(self) -> None:
            self.closed = True

    def fake_open(path: str, **kwargs: object) -> FakeReader:
        opened.append({"path": path, **kwargs})
        _ = threading.Event().wait(0.05)
        return FakeReader()

    monkeypatch.setattr(rasterio, "open", fake_open)
    monkeypatch.setattr(dem, "validate_source", lambda _: None)
    barrier = threading.Barrier(8)

    def open_after_barrier(_: int) -> object:
        _ = barrier.wait()
        return dem._open_dataset()

    with ThreadPoolExecutor(max_workers=8) as pool:
        readers = list(pool.map(open_after_barrier, range(8)))

    assert len(opened) == 1
    assert opened[0]["thread_safe"] is True
    assert all(reader is readers[0] for reader in readers)

    dem.close_dataset()
    assert isinstance(readers[0], FakeReader) and readers[0].closed
    assert dem._dataset is None
    dem.close_dataset()
