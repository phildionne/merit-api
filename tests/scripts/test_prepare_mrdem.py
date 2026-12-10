import json
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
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
    data = np.linspace(-5, 1000, 10000, dtype=np.float32).reshape(100, 100)
    data[30:40, 30:40] = -32767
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
        assert dataset.tags()["MRDEM_MAX_COMPRESSION_ERROR_M"] == "0.05"
        assert dataset.tags(ns="IMAGE_STRUCTURE")["COMPRESSION"] == "LERC_ZSTD"
        col, row = ~source_transform @ (dataset.transform.c, dataset.transform.f)
        assert col == int(col) and row == int(row)
        window = Window.from_slices((row, row + dataset.height), (col, col + dataset.width))
        with rasterio.open(source) as original:
            decoded = dataset.read(1, masked=True)
            expected = original.read(1, window=window, masked=True)
            np.testing.assert_array_equal(decoded.mask, expected.mask)
            np.testing.assert_allclose(
                decoded.compressed(), expected.compressed(), atol=0.05, rtol=0
            )
    manifest = json.loads(output.with_suffix(".json").read_text())
    assert manifest["signature"]["max_compression_error_m"] == 0.05
    initial_mtime = output.stat().st_mtime_ns
    prepare_mrdem.prepare(str(source), output, bbox)
    assert output.stat().st_mtime_ns == initial_mtime

    with rasterio.open(source, "r+") as dst:
        dst.write(np.where(data == -32767, data, data + 1), 1)
    prepare_mrdem.prepare(str(source), output, bbox)
    assert output.stat().st_mtime_ns != initial_mtime
    with rasterio.open(output) as dataset, rasterio.open(source) as original:
        np.testing.assert_allclose(
            dataset.read(1), original.read(1, window=window), atol=0.05, rtol=0
        )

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

    with pytest.raises(RuntimeError, match="byte limit 1000"):
        prepare_mrdem.prepare(str(source), output, new_bbox, max_output_bytes=1000)
    assert output.stat().st_mtime_ns == previous_mtime
    assert output.with_suffix(".json").read_text() == previous_manifest

    prepare_mrdem.prepare(str(source), output, new_bbox)
    with rasterio.open(output) as dataset:
        assert dataset.width < window.width
    assert not output.with_suffix(".partial.tif").exists()


def test_prepare_rebuilds_tail_truncated_multiblock_clip(tmp_path: Path) -> None:
    source = tmp_path / "source.tif"
    output = tmp_path / "clip.tif"
    data = np.linspace(-5, 1000, 1024 * 1024, dtype=np.float32).reshape(1024, 1024)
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
        np.testing.assert_allclose(dataset.read(1), data, atol=0.05, rtol=0)


def test_legacy_removal_requires_matching_inventory_and_preserves_other_data(
    tmp_path: Path,
) -> None:
    legacy = tmp_path / "canada/elv/cog/test_elv.tif"
    legacy.parent.mkdir(parents=True)
    _ = legacy.write_bytes(b"merit tile")
    vrt = tmp_path / "mosaic/canada_elv.vrt"
    vrt.parent.mkdir()
    _ = vrt.write_bytes(b"merit vrt")
    other = tmp_path / "mosaic/keep.vrt"
    _ = other.write_bytes(b"unrelated")
    inventory = prepare_mrdem.legacy_inventory(tmp_path)
    assert set(inventory) == {"canada/elv/cog/test_elv.tif", "mosaic/canada_elv.vrt"}
    digest = prepare_mrdem.inventory_digest(inventory)
    with pytest.raises(RuntimeError, match="does not match"):
        prepare_mrdem.remove_verified_legacy(tmp_path, None)
    assert legacy.exists() and vrt.exists()
    _ = legacy.write_bytes(b"new content")
    with pytest.raises(RuntimeError, match="does not match"):
        prepare_mrdem.remove_verified_legacy(tmp_path, digest)
    assert legacy.exists() and vrt.exists()
    new_digest = prepare_mrdem.inventory_digest(prepare_mrdem.legacy_inventory(tmp_path))
    with (
        patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=0)),
        pytest.raises(RuntimeError, match="Insufficient volume space"),
    ):
        prepare_mrdem.remove_verified_legacy(tmp_path, new_digest)
    assert legacy.exists() and vrt.exists()
    prepare_mrdem.remove_verified_legacy(tmp_path, new_digest)
    assert not legacy.exists() and not vrt.exists()
    assert other.read_bytes() == b"unrelated"


def test_legacy_inventory_refuses_symlink(tmp_path: Path) -> None:
    legacy = tmp_path / "canada/elv/cog/test_elv.tif"
    legacy.parent.mkdir(parents=True)
    target = tmp_path / "keep.tif"
    _ = target.write_bytes(b"unrelated")
    legacy.symlink_to(target)
    with pytest.raises(RuntimeError, match="Refusing symlink"):
        _ = prepare_mrdem.legacy_inventory(tmp_path)
    assert target.exists()


def test_legacy_preflight_does_not_count_hardlinked_bytes_as_reclaimable(tmp_path: Path) -> None:
    legacy = tmp_path / "canada/elv/cog/test_elv.tif"
    legacy.parent.mkdir(parents=True)
    _ = legacy.write_bytes(b"legacy tile")
    other = tmp_path / "keep.tif"
    other.hardlink_to(legacy)
    digest = prepare_mrdem.inventory_digest(prepare_mrdem.legacy_inventory(tmp_path))
    almost_enough = (
        prepare_mrdem.RAILWAY_MAX_OUTPUT_BYTES + prepare_mrdem.RAILWAY_HEADROOM_BYTES - 1
    )
    with (
        patch.object(shutil, "disk_usage", return_value=SimpleNamespace(free=almost_enough)),
        pytest.raises(RuntimeError, match="Insufficient volume space"),
    ):
        prepare_mrdem.remove_verified_legacy(tmp_path, digest)
    assert legacy.read_bytes() == b"legacy tile"
    assert other.read_bytes() == b"legacy tile"


def test_retry_cleans_stale_partial_before_space_check(tmp_path: Path) -> None:
    source = tmp_path / "source.tif"
    output = tmp_path / "clip.tif"
    partial = output.with_suffix(".partial.tif")
    _ = partial.write_bytes(b"interrupted copy")
    with rasterio.open(
        source,
        "w",
        driver="GTiff",
        width=8,
        height=8,
        count=1,
        dtype="float32",
        crs="EPSG:3979",
        transform=from_origin(1_700_000, 400_000, 30, 30),
        nodata=-32767,
    ) as dst:
        dst.write(np.ones((8, 8), dtype=np.float32), 1)

    def disk_usage(_: Path) -> SimpleNamespace:
        return SimpleNamespace(free=0 if partial.exists() else 5_000_000_000)

    with patch.object(shutil, "disk_usage", side_effect=disk_usage):
        prepare_mrdem.prepare(str(source), output, (-82, 43, -51, 63), max_output_bytes=100_000)
    assert output.exists()
    assert not partial.exists()


def test_isolated_cog_writer_cannot_exceed_byte_limit(tmp_path: Path) -> None:
    source = tmp_path / "source.tif"
    output = tmp_path / "partial.tif"
    with rasterio.open(
        source,
        "w",
        driver="GTiff",
        width=512,
        height=512,
        count=1,
        dtype="float32",
        crs="EPSG:3979",
        transform=from_origin(1_700_000, 400_000, 30, 30),
        nodata=-32767,
    ) as dst:
        dst.write(np.random.default_rng(33).uniform(0, 1000, (512, 512)).astype(np.float32), 1)
    result = subprocess.run(
        [
            sys.executable,
            str(Path(prepare_mrdem.__file__)),
            "--copy-vrt",
            str(source),
            "--output",
            str(output),
            "--max-output-bytes",
            "1000",
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert not output.exists() or output.stat().st_size <= 1000


def test_unsafe_railway_destination_cannot_remove_legacy(tmp_path: Path) -> None:
    root = tmp_path / "data"
    legacy = root / "canada/elv/cog/test_elv.tif"
    legacy.parent.mkdir(parents=True)
    _ = legacy.write_bytes(b"legacy")
    other = tmp_path / "other"
    other.mkdir()
    (root / "mrdem").symlink_to(other, target_is_directory=True)
    digest = prepare_mrdem.inventory_digest(prepare_mrdem.legacy_inventory(root))
    with pytest.raises(RuntimeError, match="Refusing symlink"):
        prepare_mrdem.prepare(
            "missing.tif",
            root / "mrdem/quebec-dtm.tif",
            (-82, 43, -51, 63),
            legacy_root=root,
            expected_legacy_digest=digest,
        )
    assert legacy.read_bytes() == b"legacy"


def test_retain_legacy_uses_only_available_space_and_never_deletes(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    root = tmp_path / "data"
    legacy = root / "canada/elv/cog/test_elv.tif"
    legacy.parent.mkdir(parents=True)
    _ = legacy.write_bytes(b"legacy")
    output = root / "mrdem/quebec-dtm.tif"
    source = tmp_path / "source.tif"
    with rasterio.open(
        source,
        "w",
        driver="GTiff",
        width=8,
        height=8,
        count=1,
        dtype="float32",
        crs="EPSG:3979",
        transform=from_origin(1_700_000, 400_000, 30, 30),
        nodata=-32767,
    ) as dst:
        dst.write(np.ones((8, 8), dtype=np.float32), 1)
    digest = prepare_mrdem.inventory_digest(prepare_mrdem.legacy_inventory(root))
    with patch.object(
        shutil,
        "disk_usage",
        return_value=SimpleNamespace(free=prepare_mrdem.RAILWAY_HEADROOM_BYTES + 100_000),
    ):
        prepare_mrdem.prepare(
            str(source),
            output,
            (-82, 43, -51, 63),
            max_output_bytes=prepare_mrdem.RAILWAY_MAX_OUTPUT_BYTES,
            legacy_root=root,
            expected_legacy_digest=digest,
            retain_legacy=True,
        )
    assert "MRDEM byte limit 100,000" in capsys.readouterr().out
    assert 0 < output.stat().st_size <= 100_000
    assert legacy.read_bytes() == b"legacy"
