import os
import shutil
import subprocess
from pathlib import Path

import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin

SCRIPTS = Path(__file__).resolve().parents[2] / "scripts"
pytestmark = pytest.mark.skipif(shutil.which("gdalbuildvrt") is None, reason="requires GDAL CLI")


def run(*args: str | Path) -> None:
    _ = subprocess.run(
        args,
        check=True,
        stdout=subprocess.DEVNULL,
        env={**os.environ, "BBOX_MIN_LON": "123", "BBOX_MAX_LAT": "22"},
    )


def test_mosaics_match_original_full_tiles(tmp_path: Path) -> None:
    scripts = tmp_path / "scripts"
    scripts.mkdir()
    for name in (
        "build_vrt.sh",
        "tile_cache.sh",
        "mosaic_grid.py",
        "make_hypsometric_overlay.sh",
        "build_overlay_band_vrts.sh",
    ):
        _ = shutil.copy(SCRIPTS / name, scripts)
    inputs = tmp_path / "data/canada/elv/cog"
    inputs.mkdir(parents=True)
    originals: list[Path] = []
    for name, x, y, dx, dy, crop, burn in (
        ("a", -74.00041666666667, 48.0, 0.00083, 0.00123, True, 35),
        ("b", -74.001, 48.003, 0.00104, 0.00107, True, 75),
        ("c", -73.991, 47.999, 0.0007298765432109876, 0.00081, False, 110),
    ):
        padded = tmp_path / f"{name}_legacy.tif"
        pixels = np.zeros((18, 21), dtype="uint8")
        pixels[5:10, 3:10] = burn + np.arange(35).reshape(5, 7)
        with rasterio.open(
            padded,
            "w",
            driver="GTiff",
            width=21,
            height=18,
            count=1,
            dtype="uint8",
            nodata=0,
            transform=from_origin(x, y, dx, dy),
        ) as dataset:
            dataset.write(pixels, 1)
        originals.append(padded)
        cog = inputs / f"{name}_elv.tif"
        if crop:
            tag = f"21 18 {x} {y} {dx} {dy}"
            run(
                "gdal_translate",
                "-q",
                "-srcwin",
                "2",
                "4",
                "9",
                "7",
                "-of",
                "COG",
                "-mo",
                f"MERIT_FULL_GRID={tag}",
                padded,
                cog,
            )
        else:
            _ = shutil.copy(padded, cog)

    baseline = tmp_path / "original.vrt"
    run("gdalbuildvrt", "-q", baseline, *originals)
    for script in ("build_vrt.sh", "make_hypsometric_overlay.sh", "build_overlay_band_vrts.sh"):
        run("bash", scripts / script)

    elevation = tmp_path / "data/mosaic/canada_elv.vrt"
    overlays = tmp_path / "data/overlays"
    overlay = overlays / "mosaic_elvhypsometric.vrt"
    band_vrts = [overlays / f"mosaic_elvhypsometric_{suffix}.vrt" for suffix in "rgb"]
    with rasterio.open(baseline) as original:
        expected = original.read(1)
        assert expected.min() == 0
        assert expected.max() >= 110
        for path in (elevation, overlay, *band_vrts):
            with rasterio.open(path) as actual:
                assert actual.shape == original.shape
                assert actual.transform == original.transform
                if path == elevation:
                    assert (actual.read(1) == expected).all()
                elif path == overlay:
                    assert ((actual.read(4) > 0) == (expected != 0)).all()

    outputs = [elevation, overlay, *band_vrts]
    mtimes = [p.stat().st_mtime_ns for p in outputs]
    run("bash", scripts / "build_vrt.sh")
    run("bash", scripts / "build_overlay_band_vrts.sh")
    assert [p.stat().st_mtime_ns for p in outputs] == mtimes
