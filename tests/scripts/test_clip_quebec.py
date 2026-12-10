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
    for name in ("clip_quebec.sh", "raster_window.py", "tile_cache.sh"):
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


def run_bbox_stage(
    base: Path, name: str, bbox: list[str], **env: str
) -> subprocess.CompletedProcess[str]:
    keys = ("BBOX_MIN_LON", "BBOX_MIN_LAT", "BBOX_MAX_LON", "BBOX_MAX_LAT")
    return subprocess.run(
        ["bash", str(base / "scripts" / name)],
        check=False,
        capture_output=True,
        text=True,
        env={**os.environ, **dict(zip(keys, bbox)), **env},
    )


def run_clip(base: Path, bbox: list[str], **env: str) -> subprocess.CompletedProcess[str]:
    return run_bbox_stage(base, "clip_quebec.sh", bbox, **env)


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
    assert {path.name for path in (tmp_path / "data/canada/elv/clipped").iterdir()} == {
        ".empty-selection"
    }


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


def write_tile(path: Path, west: float, values: list[float]) -> None:
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=len(values),
        height=1,
        count=1,
        dtype="float32",
        crs="EPSG:4326",
        transform=from_origin(west, 47, 1, 1),
        nodata=-9999,
    ) as ds:
        ds.write(np.array([values], dtype="float32"), 1)


def run_stage(base: Path, name: str) -> None:
    result = subprocess.run(
        ["bash", base / "scripts" / name], check=False, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr


def prepare_pipeline(base: Path) -> None:
    scripts = base / "scripts"
    scripts.mkdir()
    for name in (
        "unpack_and_discover.sh",
        "cleanup_intermediate_data.sh",
        "clip_quebec.sh",
        "raster_window.py",
        "tile_cache.sh",
        "cogify.sh",
        "build_vrt.sh",
        "mosaic_grid.py",
    ):
        _ = shutil.copy(SCRIPTS / name, scripts)


def test_pipeline_invalidates_changed_bbox_sources_and_removed_tiles(tmp_path: Path) -> None:
    prepare_pipeline(tmp_path)
    scripts = tmp_path / "scripts"
    sources = tmp_path / "data/raw/tifs"
    sources.mkdir(parents=True)
    main_tile = sources / "main_elv.tif"
    west_tile = sources / "west_elv.tif"
    write_tile(main_tile, -72, [100, 200])
    write_tile(west_tile, -73, [50])
    clipped = tmp_path / "data/canada/elv/clipped"
    cogs = tmp_path / "data/canada/elv/cog"
    vrt = tmp_path / "data/mosaic/canada_elv.vrt"

    def pipeline(bbox: list[str]) -> None:
        result = run_clip(tmp_path, bbox, PARALLEL="1")
        assert result.returncode == 0, result.stderr
        run_stage(tmp_path, "cogify.sh")
        run_stage(tmp_path, "build_vrt.sh")

    full_bbox = ["-73", "46", "-70", "47"]
    pipeline(full_bbox)
    with rasterio.open(vrt) as ds:
        assert ds.bounds.left == -73
        np.testing.assert_array_equal(ds.read(1), [[50, 100, 200]])
    paths = [clipped / main_tile.name, cogs / main_tile.name, vrt]
    mtimes = [path.stat().st_mtime_ns for path in paths]
    pipeline(full_bbox)
    assert [path.stat().st_mtime_ns for path in paths] == mtimes

    # Removal alone must invalidate the VRT without rebuilding the unchanged COG.
    west_tile.unlink()
    pipeline(full_bbox)
    assert not (clipped / west_tile.name).exists()
    assert not (cogs / west_tile.name).exists()
    assert paths[1].stat().st_mtime_ns == mtimes[1]
    with rasterio.open(vrt) as ds:
        assert not any(west_tile.name in path for path in ds.files)
        np.testing.assert_array_equal(ds.read(1), [[-9999, 100, 200]])

    # A new bbox must regenerate the same basename, including its original grid.
    east_bbox = ["-71", "46", "-70", "47"]
    pipeline(east_bbox)
    with rasterio.open(vrt) as ds:
        assert ds.bounds.left == -71
        np.testing.assert_array_equal(ds.read(1), [[200]])

    # A same-path replacement with a preserved mtime is still a new input.
    original = main_tile.stat()
    replacement = sources / "replacement.tif"
    write_tile(replacement, -72, [100, 300])
    os.utime(replacement, ns=(original.st_atime_ns, original.st_mtime_ns))
    _ = replacement.replace(main_tile)
    pipeline(east_bbox)
    with rasterio.open(vrt) as ds:
        np.testing.assert_array_equal(ds.read(1), [[300]])

    # A tile that remains in discovery but no longer overlaps cannot retain its old clip.
    write_tile(west_tile, -73, [50])
    pipeline(full_bbox)
    pipeline(east_bbox)
    assert not (clipped / west_tile.name).exists()
    assert not (cogs / west_tile.name).exists()

    # A successful empty selection removes all old coverage. Merely having no
    # clips (e.g. after intermediate cleanup) must not delete retained COGs.
    for path in clipped.iterdir():
        path.unlink()
    missing_clips = subprocess.run(["bash", scripts / "cogify.sh"], check=False)
    assert missing_clips.returncode != 0
    assert paths[1].exists()
    result = run_clip(tmp_path, ["-69", "46", "-68", "47"], PARALLEL="1")
    assert result.returncode == 0, result.stderr
    run_stage(tmp_path, "cogify.sh")
    assert not list(cogs.glob("*.tif"))
    empty_vrt = subprocess.run(["bash", scripts / "build_vrt.sh"], check=False)
    assert empty_vrt.returncode != 0
    assert not vrt.exists()


@pytest.mark.parametrize("mixed", [False, True])
def test_empty_discovery_invalidates_coverage_but_cleanup_does_not(
    tmp_path: Path, mixed: bool
) -> None:
    prepare_pipeline(tmp_path)
    extracted = tmp_path / "data/raw/extracted"
    extracted.mkdir(parents=True)
    tile = extracted / "n45w075_elv.tif"
    bbox = ["-74", "46", "-72", "47"]
    cogs = tmp_path / "data/canada/elv/cog"
    vrt = tmp_path / "data/mosaic/canada_elv.vrt"

    def prepare_coverage() -> None:
        write_tile(tile, -74, [100, 200])
        if mixed:
            write_tile(extracted / "n45w070_upa.tif", -69, [500])
        result = run_bbox_stage(tmp_path, "unpack_and_discover.sh", bbox, FORCE="0")
        assert result.returncode == 0, result.stderr
        result = run_clip(tmp_path, bbox, PARALLEL="1")
        assert result.returncode == 0, result.stderr
        run_stage(tmp_path, "cogify.sh")
        run_stage(tmp_path, "build_vrt.sh")
        assert (cogs / tile.name).exists() and vrt.exists()

    prepare_coverage()
    run_stage(tmp_path, "cleanup_intermediate_data.sh")
    assert run_clip(tmp_path, bbox).returncode != 0
    missing_clips = subprocess.run(
        ["bash", tmp_path / "scripts/cogify.sh"], capture_output=True, check=False
    )
    assert missing_clips.returncode != 0
    assert (cogs / tile.name).exists() and vrt.exists()

    prepare_coverage()
    empty_bbox = ["-69", "46", "-68", "47"]
    result = run_bbox_stage(tmp_path, "unpack_and_discover.sh", empty_bbox, FORCE="0")
    assert result.returncode == 0, result.stderr
    if mixed:
        assert (tmp_path / "data/raw/tifs/n45w070_upa.tif").is_symlink()
    # The marker applies only to the bbox that discovery selected.
    assert run_clip(tmp_path, bbox).returncode != 0
    assert (tmp_path / "data/canada/elv/clipped" / tile.name).exists()
    result = run_clip(tmp_path, empty_bbox, PARALLEL="1")
    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "data/canada/elv/clipped" / tile.name).exists()
    run_stage(tmp_path, "cogify.sh")
    assert not (cogs / tile.name).exists()
    empty_vrt = subprocess.run(
        ["bash", tmp_path / "scripts/build_vrt.sh"], capture_output=True, check=False
    )
    assert empty_vrt.returncode != 0
    assert not vrt.exists()


@pytest.mark.parametrize("upa_selected", [False, True])
def test_discovery_without_any_elevation_source_preserves_coverage(
    tmp_path: Path, upa_selected: bool
) -> None:
    prepare_pipeline(tmp_path)
    extracted = tmp_path / "data/raw/extracted"
    extracted.mkdir(parents=True)
    tile = extracted / "n45w075_elv.tif"
    write_tile(tile, -74, [100, 200])
    bbox = ["-74", "46", "-72", "47"]
    result = run_bbox_stage(tmp_path, "unpack_and_discover.sh", bbox, FORCE="0")
    assert result.returncode == 0, result.stderr
    result = run_clip(tmp_path, bbox, PARALLEL="1")
    assert result.returncode == 0, result.stderr
    run_stage(tmp_path, "cogify.sh")
    run_stage(tmp_path, "build_vrt.sh")

    # An earlier empty selection must not authorize pruning after elevation
    # sources disappear entirely, even if another variable is discovered.
    new_bbox = ["-69", "46", "-68", "47"]
    result = run_bbox_stage(tmp_path, "unpack_and_discover.sh", new_bbox, FORCE="0")
    assert result.returncode == 0, result.stderr
    marker = tmp_path / "data/raw/tifs/.empty-selection"
    assert marker.is_file()
    tile.unlink()
    if upa_selected:
        write_tile(extracted / "n45w070_upa.tif", -69, [500])
    else:
        write_tile(extracted / "n45w075_upa.tif", -74, [500])
    result = run_bbox_stage(tmp_path, "unpack_and_discover.sh", new_bbox, FORCE="0")
    assert not marker.exists()
    assert result.returncode == (0 if upa_selected else 1)
    assert run_clip(tmp_path, new_bbox, PARALLEL="1").returncode != 0
    assert (tmp_path / "data/canada/elv/clipped" / tile.name).exists()
    assert (tmp_path / "data/canada/elv/cog" / tile.name).exists()
    with rasterio.open(tmp_path / "data/mosaic/canada_elv.vrt") as dataset:
        np.testing.assert_array_equal(dataset.read(1), [[100, 200]])


@pytest.mark.parametrize("stage", ["clip", "cog"])
def test_failed_refresh_preserves_last_good_tile(tmp_path: Path, stage: str) -> None:
    prepare_pipeline(tmp_path)
    sources = tmp_path / "data/raw/tifs"
    sources.mkdir(parents=True)
    tile = sources / "main_elv.tif"
    write_tile(tile, -72, [100, 200])
    bbox = ["-72", "46", "-70", "47"]
    result = run_clip(tmp_path, bbox, PARALLEL="1")
    assert result.returncode == 0, result.stderr
    run_stage(tmp_path, "cogify.sh")
    run_stage(tmp_path, "build_vrt.sh")
    directory = "clipped" if stage == "clip" else "cog"
    output = tmp_path / "data/canada/elv" / directory / tile.name
    stamp = output.with_name(output.name + ".source")
    previous_output, previous_stamp = output.read_bytes(), stamp.read_bytes()

    flag = "-srcwin" if stage == "clip" else "COG"
    shim = tmp_path / "gdal_translate"
    _ = shim.write_text(
        f"""#!/bin/sh
for arg; do if [ "$arg" = '{flag}' ]; then
for last; do :; done; echo partial > "$last"; exit 9; fi; done
exec "{shutil.which("gdal_translate")}" "$@"
"""
    )
    shim.chmod(0o755)
    path = f"{tmp_path}:{os.environ['PATH']}"
    write_tile(tile, -72, [300, 400])
    if stage == "clip":
        result = run_clip(tmp_path, bbox, PARALLEL="1", PATH=path)
    else:
        result = run_clip(tmp_path, bbox, PARALLEL="1")
        assert result.returncode == 0, result.stderr
        result = subprocess.run(
            ["bash", tmp_path / "scripts/cogify.sh"],
            env={**os.environ, "PATH": path},
            check=False,
            capture_output=True,
            text=True,
        )
    assert result.returncode != 0
    assert output.read_bytes() == previous_output
    assert stamp.read_bytes() == previous_stamp
    assert not list(output.parent.glob(f".{stage}.*"))
    with rasterio.open(tmp_path / "data/mosaic/canada_elv.vrt") as dataset:
        np.testing.assert_array_equal(dataset.read(1), [[100, 200]])


def test_vrt_invalidates_renamed_symlink(tmp_path: Path) -> None:
    prepare_pipeline(tmp_path)
    cogs = tmp_path / "data/canada/elv/cog"
    cogs.mkdir(parents=True)
    target = tmp_path / "target.tif"
    write_tile(target, -72, [100, 200])
    old_path = cogs / "old.tif"
    old_path.symlink_to(target)
    run_stage(tmp_path, "build_vrt.sh")
    vrt = tmp_path / "data/mosaic/canada_elv.vrt"
    assert "old.tif" in vrt.read_text()
    _ = old_path.rename(cogs / "new.tif")
    run_stage(tmp_path, "build_vrt.sh")
    assert "old.tif" not in vrt.read_text()
    assert "new.tif" in vrt.read_text()
    with rasterio.open(vrt) as dataset:
        np.testing.assert_array_equal(dataset.read(1), [[100, 200]])
