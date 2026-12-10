"""Prepare a local, native-grid Québec MRDEM-30 DTM COG."""

import argparse
import fcntl
import json
import math
import os
import subprocess
from pathlib import Path
from typing import cast
from urllib.request import Request, urlopen

import rasterio
from rasterio.warp import transform_bounds
from rasterio.windows import from_bounds

from merit_api.dem import validate_grid, validate_source

SOURCE = "https://canelevation-dem.s3.ca-central-1.amazonaws.com/mrdem-30/mrdem-30-dtm.tif"
DEFAULT_BBOX = (-82.0, 43.0, -51.0, 63.0)
DEFAULT_OUTPUT = "/data/mrdem/quebec-dtm.tif"
OPTIONS = ["COMPRESS=DEFLATE", "PREDICTOR=3", "BIGTIFF=YES", "OVERVIEWS=NONE", "NUM_THREADS=2"]
GDAL_ENV = {
    "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
    "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif",
    "GDAL_CACHEMAX": "128",
    "GDAL_HTTP_MAX_RETRY": "5",
    "GDAL_HTTP_RETRY_DELAY": "2",
    "GDAL_HTTP_MULTIRANGE": "YES",
}


def source_identity(source: str) -> dict[str, str | int | None]:
    if source.startswith("https://"):
        with urlopen(Request(source, method="HEAD"), timeout=60) as response:
            headers = response.headers
            etag = headers.get("ETag")
            if not etag:
                raise RuntimeError("MRDEM source has no ETag")
            return {
                "etag": etag,
                "length": headers.get("Content-Length"),
                "modified": headers.get("Last-Modified"),
            }
    stat = Path(source).stat()
    return {
        "length": stat.st_size,
        "modified_ns": stat.st_mtime_ns,
        "changed_ns": stat.st_ctime_ns,
        "device": stat.st_dev,
        "inode": stat.st_ino,
    }


def source_window(source: str, bbox: tuple[float, float, float, float]) -> tuple[int, ...]:
    with (
        rasterio.Env(**{**GDAL_ENV, "GDAL_CACHEMAX": 128 * 1024 * 1024}),
        rasterio.open(source) as dataset,
    ):
        validate_grid(dataset)
        bounds = transform_bounds("EPSG:4326", dataset.crs, *bbox, densify_pts=100)
        window = from_bounds(*bounds, transform=dataset.transform)
        left = max(0, math.floor(window.col_off) - 1)
        top = max(0, math.floor(window.row_off) - 1)
        right = min(dataset.width, math.ceil(window.col_off + window.width) + 1)
        bottom = min(dataset.height, math.ceil(window.row_off + window.height) + 1)
        if left >= right or top >= bottom:
            raise ValueError("Requested bounds do not intersect the MRDEM raster")
        return left, top, right - left, bottom - top


def prepare(source: str, output: Path, bbox: tuple[float, float, float, float]) -> None:
    west, south, east, north = bbox
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError("Expected ordered west south east north bounds in degrees")

    output.parent.mkdir(parents=True, exist_ok=True)
    manifest = output.with_suffix(".json")
    temporary = output.with_suffix(".partial.tif")
    temporary_manifest = manifest.with_suffix(".partial.json")
    raster_source = f"/vsicurl/{source}" if source.startswith("https://") else source
    with output.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        identity = source_identity(source)
        signature = {
            "version": 1,
            "source": source,
            "identity": identity,
            "bbox": list(bbox),
            "options": OPTIONS,
        }
        if output.exists() and manifest.exists():
            try:
                cached = json.loads(manifest.read_text())
                if cached == {"signature": signature, "output_bytes": output.stat().st_size}:
                    with rasterio.open(output) as dataset:
                        validate_source(dataset)
                    print(f"MRDEM clip is current: {output}", flush=True)
                    return
            except ValueError, OSError:
                pass
        temporary.unlink(missing_ok=True)
        temporary_manifest.unlink(missing_ok=True)
        try:
            window = source_window(raster_source, bbox)
            print(f"Preparing MRDEM source window {window} into {output}", flush=True)
            command = [
                "gdal_translate",
                "-of",
                "COG",
                "-srcwin",
                *map(str, window),
                *[arg for option in OPTIONS for arg in ("-co", option)],
                raster_source,
                str(temporary),
            ]
            _ = subprocess.run(
                command,
                check=True,
                env={**os.environ, **GDAL_ENV, "CPL_TMPDIR": str(output.parent)},
            )
            with rasterio.open(temporary) as dataset:
                validate_source(dataset)
                if (dataset.width, dataset.height) != window[2:]:
                    raise RuntimeError("MRDEM clip has unexpected dimensions")
            if source_identity(source) != identity:
                raise RuntimeError("MRDEM source changed during preparation")
            _ = temporary_manifest.write_text(
                json.dumps(
                    {"signature": signature, "output_bytes": temporary.stat().st_size}, indent=2
                )
                + "\n"
            )
            manifest.unlink(missing_ok=True)
            _ = temporary.replace(output)
            _ = temporary_manifest.replace(manifest)
            print(f"Prepared {output} ({output.stat().st_size:,} bytes)", flush=True)
        finally:
            temporary.unlink(missing_ok=True)
            temporary_manifest.unlink(missing_ok=True)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--source", default=SOURCE)
    _ = parser.add_argument("--output", type=Path, default=os.getenv("MRDEM_PATH", DEFAULT_OUTPUT))
    _ = parser.add_argument("--bbox", nargs=4, type=float, default=DEFAULT_BBOX)
    args = parser.parse_args()
    prepare(
        cast(str, args.source),
        cast(Path, args.output),
        cast(tuple[float, float, float, float], tuple(args.bbox)),
    )


if __name__ == "__main__":
    main()
