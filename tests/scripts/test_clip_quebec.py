import os
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
pytestmark = pytest.mark.skipif(
    not all(shutil.which(tool) for tool in ("gdalwarp", "gdal_translate", "gdal_footprint")),
    reason="GDAL command-line tools required",
)


def prepare(base: Path, mode: str) -> tuple[Path, list[str]]:
    scripts = base / "scripts"
    scripts.mkdir()
    for name in ("clip_quebec.sh", "raster_window.py"):
        _ = shutil.copy(SCRIPTS / name, scripts)
    inputs = base / "data/raw/tifs"
    inputs.mkdir(parents=True)
    src = inputs / "gradient_elv.tif"
    projected = mode == "projected"
    bbox = ["-78.21", "42.39", "-70.89", "48.2"]
    gt = from_origin(430000, 5170000, 750, 850) if projected else from_origin(-77, 46, 0.01, 0.023)
    width, height = 400, 270
    if mode == "half-pixel":
        width, height = 551, 180
        gt = from_origin(-75.0005, 50.0005, 0.001, 0.001)
        bbox = ["-75.095", "49.692", "-74.796", "50.223"]
    with rasterio.open(
        src,
        "w",
        driver="GTiff",
        width=width,
        height=height,
        dtype="int32",
        count=1,
        crs="EPSG:32618" if projected else "EPSG:4326",
        transform=gt,
        nodata=-9999,
    ) as ds:
        ds.write(np.arange(height * width, dtype="int32").reshape(height, width), 1)
        if mode in ("legacy", "projected"):
            ds.update_tags(description="EPSG:4326")
    return src, bbox


def run_clip(base: Path, bbox: list[str], **env: str) -> subprocess.CompletedProcess[str]:
    keys = ("BBOX_MIN_LON", "BBOX_MIN_LAT", "BBOX_MAX_LON", "BBOX_MAX_LAT")
    return subprocess.run(
        ["bash", str(base / "scripts/clip_quebec.sh")],
        check=False,
        capture_output=True,
        text=True,
        env={**os.environ, **dict(zip(keys, bbox)), **env},
    )


@pytest.mark.parametrize("mode", ["standard", "legacy", "projected", "half-pixel"])
def test_crop_reconstructs_original_full_clip(tmp_path: Path, mode: str) -> None:
    src, bbox = prepare(tmp_path, mode)
    full = tmp_path / "full.tif"
    if mode == "legacy":
        command = ["gdal_translate", "-projwin", bbox[0], bbox[3], bbox[2], bbox[1], "-a_nodata"]
    else:
        command = [
            "gdalwarp",
            "-te",
            *bbox,
            "-t_srs",
            "EPSG:4326",
            "-r",
            "near",
            "-multi",
            "-wo",
            "NUM_THREADS=ALL_CPUS",
            "-dstnodata",
        ]
    _ = subprocess.run([*command, "-9999", src, full], check=True)
    result = run_clip(tmp_path, bbox, PARALLEL="1")
    assert result.returncode == 0, result.stderr
    clipped = tmp_path / "data/canada/elv/clipped" / src.name
    with rasterio.open(full) as reference, rasterio.open(clipped) as actual:
        width, height, x, y, dx, dy = map(float, actual.tags()["MERIT_FULL_GRID"].split())
        assert (width, height, x, y, dx, dy) == (
            reference.width,
            reference.height,
            reference.transform.c,
            reference.transform.f,
            reference.transform.a,
            -reference.transform.e,
        )
        assert actual.width < width and actual.height < height
        col, row = ~reference.transform @ (actual.transform.c, actual.transform.f)
        assert abs(col - round(col)) < 1e-8 and abs(row - round(row)) < 1e-8
        expected = reference.read(1)
        rows, cols = np.nonzero(expected != -9999)
        assert round(row) <= max(0, rows.min() - 1)
        assert round(col) <= max(0, cols.min() - 1)
        assert round(row) + actual.height >= min(reference.height, rows.max() + 2)
        assert round(col) + actual.width >= min(reference.width, cols.max() + 2)
        restored = np.full_like(expected, -9999)
        restored[
            round(row) : round(row) + actual.height, round(col) : round(col) + actual.width
        ] = actual.read(1)
        np.testing.assert_array_equal(restored, expected)


def test_touching_source_skips(tmp_path: Path) -> None:
    _, bbox = prepare(tmp_path, "legacy")
    bbox[0] = "-73"
    result = run_clip(tmp_path, bbox)
    assert result.returncode == 0, result.stderr
    assert not list((tmp_path / "data/canada/elv/clipped").iterdir())


def test_worker_failure_cleans_up_and_fails_parent(tmp_path: Path) -> None:
    _, bbox = prepare(tmp_path, "standard")
    shim = tmp_path / "gdal_translate"
    _ = shim.write_text(
        f"""#!/bin/sh
for arg; do if [ "$arg" = -srcwin ]; then
for last; do :; done; echo partial > "$last"; exit 9; fi; done
exec "{shutil.which("gdal_translate")}" "$@"
"""
    )
    shim.chmod(0o755)
    result = run_clip(tmp_path, bbox, PATH=f"{tmp_path}:{os.environ['PATH']}")
    assert result.returncode != 0
    assert not list((tmp_path / "data/canada/elv/clipped").iterdir())
