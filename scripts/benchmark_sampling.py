"""Compare per-point and windowed DEM sampling on line and scattered batches.

Usage: uv run python scripts/benchmark_sampling.py [DEM_PATH] [--runs N]
"""

import argparse
import random
import statistics
import time
from collections.abc import Callable, Sequence
from functools import partial
from pathlib import Path
from typing import cast

import rasterio

from merit_api import dem

DEFAULT_DEM = Path(__file__).resolve().parents[1] / "data" / "mosaic" / "canada_elv.vrt"
SIZES = (1, 8, 16, 32, 64, 128, 1000, 5000)


def line_points(count: int) -> list[tuple[float, float]]:
    start_lat, start_lng, end_lat, end_lng = 46.2, -71.8, 46.5, -71.2
    if count == 1:
        return [(start_lat, start_lng)]
    return [
        (
            start_lat + (end_lat - start_lat) * idx / (count - 1),
            start_lng + (end_lng - start_lng) * idx / (count - 1),
        )
        for idx in range(count)
    ]


def scattered_points(count: int) -> list[tuple[float, float]]:
    rng = random.Random(42)
    return [(rng.uniform(46.0, 47.0), rng.uniform(-72.0, -70.0)) for _ in range(count)]


def unique_rounded(points: Sequence[tuple[float, float]]) -> list[tuple[float, float]]:
    return list(dict.fromkeys((round(lat, 5), round(lng, 5)) for lat, lng in points))


def sample_windowed(
    ds: dem.WindowedDataset,
    coords: Sequence[tuple[float, float]],
) -> list[float]:
    rows, cols = dem._pixel_indexes(ds, coords)
    return dem._read_windows(ds, len(coords), rows, cols, dem._window_groups(ds, rows, cols))


def median_ms(fn: Callable[[], object], runs: int) -> float:
    _ = fn()
    timings: list[float] = []
    for _ in range(runs):
        start = time.perf_counter()
        _ = fn()
        timings.append((time.perf_counter() - start) * 1000.0)
    return statistics.median(timings)


def main() -> None:
    parser = argparse.ArgumentParser()
    _ = parser.add_argument("dem_path", nargs="?", default=str(DEFAULT_DEM))
    _ = parser.add_argument("--runs", type=int, default=15)
    args = parser.parse_args()
    dem_path = cast(str, args.dem_path)
    runs = cast(int, args.runs)

    with rasterio.open(dem_path, thread_safe=True) as ds:
        windowed = cast(dem.WindowedDataset, ds)
        dem._dataset = windowed
        print("| pattern | points | windows | per-point ms | windowed ms | sample_points ms |")
        print("|---|---:|---:|---:|---:|---:|")
        for name, make in (("line", line_points), ("scattered", scattered_points)):
            for size in SIZES:
                points = make(size)
                coords = unique_rounded(points)
                rows, cols = dem._pixel_indexes(windowed, coords)
                window_count = len(dem._window_groups(windowed, rows, cols))
                assert dem._sample_pointwise(windowed, coords) == sample_windowed(windowed, coords)
                pointwise = median_ms(partial(dem._sample_pointwise, windowed, coords), runs)
                batched = median_ms(partial(sample_windowed, windowed, coords), runs)
                public = median_ms(partial(dem.sample_points, points), runs)
                cells = (name, size, window_count, f"{pointwise:.2f}", f"{batched:.2f}")
                print("| " + " | ".join(str(cell) for cell in cells) + f" | {public:.2f} |")
        dem._dataset = None


if __name__ == "__main__":
    main()
