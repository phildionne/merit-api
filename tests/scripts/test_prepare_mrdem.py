import shutil
import subprocess
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from rasterio.warp import transform
from rasterio.windows import Window

from scripts import prepare_mrdem

pytestmark = pytest.mark.skipif(shutil.which("gdal_translate") is None, reason="GDAL CLI required")


def test_prepare_native_grid_and_invalidates_when_source_or_bbox_changes(tmp_path: Path) -> None:
    source = tmp_path / "source.tif"
    output = tmp_path / "mrdem" / "clip.tif"
    source_transform = from_origin(1_700_000, 400_000, 30, 30)
    data = np.arange(10000, dtype=np.float32).reshape(100, 100)
    with rasterio.open(
        source,
        "w",
        driver="GTiff",
        width=100,
        height=100,
        count=1,
        dtype="float32",
        crs="EPSG:3979",
        transform=source_transform,
        nodata=-32767,
    ) as dst:
        dst.write(data, 1)
    geographic = transform("EPSG:3979", "EPSG:4326", [1_700_600, 1_702_400], [397_600, 399_400])
    lngs, lats = geographic[0], geographic[1]
    bbox = (min(lngs), min(lats), max(lngs), max(lats))
    prepare_mrdem.prepare(str(source), output, bbox)
    with rasterio.open(output) as dataset:
        assert dataset.crs == rasterio.crs.CRS.from_epsg(3979)
        assert dataset.nodata == -32767
        col, row = ~source_transform @ (dataset.transform.c, dataset.transform.f)
        assert col == int(col) and row == int(row)
        window = Window.from_slices((row, row + dataset.height), (col, col + dataset.width))
        with rasterio.open(source) as original:
            np.testing.assert_array_equal(dataset.read(1), original.read(1, window=window))
    initial_mtime = output.stat().st_mtime_ns
    prepare_mrdem.prepare(str(source), output, bbox)
    assert output.stat().st_mtime_ns == initial_mtime

    with rasterio.open(source, "r+") as dst:
        dst.write(data + 1, 1)
    prepare_mrdem.prepare(str(source), output, bbox)
    assert output.stat().st_mtime_ns != initial_mtime
    with rasterio.open(output) as dataset, rasterio.open(source) as original:
        np.testing.assert_array_equal(dataset.read(1), original.read(1, window=window))

    west, south, east, north = bbox
    new_bbox = (west, south, (west + east) / 2, north)
    previous_mtime = output.stat().st_mtime_ns
    previous_manifest = output.with_suffix(".json").read_text()
    with (
        patch.object(
            subprocess,
            "run",
            side_effect=subprocess.CalledProcessError(1, "gdal_translate"),
        ),
        pytest.raises(subprocess.CalledProcessError),
    ):
        prepare_mrdem.prepare(str(source), output, new_bbox)
    assert output.stat().st_mtime_ns == previous_mtime
    assert output.with_suffix(".json").read_text() == previous_manifest

    prepare_mrdem.prepare(str(source), output, new_bbox)
    with rasterio.open(output) as dataset:
        assert dataset.width < window.width
    assert not output.with_suffix(".partial.tif").exists()


def test_prepare_rebuilds_tail_truncated_multiblock_clip(tmp_path: Path) -> None:
    source = tmp_path / "source.tif"
    output = tmp_path / "clip.tif"
    data = np.arange(1024 * 1024, dtype=np.float32).reshape(1024, 1024)
    with rasterio.open(
        source,
        "w",
        driver="GTiff",
        width=1024,
        height=1024,
        count=1,
        dtype="float32",
        crs="EPSG:3979",
        transform=from_origin(1_700_000, 400_000, 30, 30),
        nodata=-32767,
    ) as dst:
        dst.write(data, 1)
    bbox = (-82.0, 43.0, -51.0, 63.0)
    prepare_mrdem.prepare(str(source), output, bbox)
    initial_size = output.stat().st_size
    with rasterio.open(output) as dataset:
        assert dataset.width == 1024
        offset = int(dataset.get_tag_item("BLOCK_OFFSET_1_1", "TIFF", bidx=1))
    with output.open("r+b") as fh:
        _ = fh.truncate(offset)
    assert output.stat().st_size < initial_size
    prepare_mrdem.prepare(str(source), output, bbox)
    assert output.stat().st_size == initial_size
    with rasterio.open(output) as dataset:
        np.testing.assert_array_equal(dataset.read(1), data)
