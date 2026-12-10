"""Prepare a local, native-grid Québec MRDEM-30 DTM COG."""

import argparse
import fcntl
import hashlib
import json
import math
import os
import shutil
import subprocess
from pathlib import Path
from typing import cast
from urllib.request import Request, urlopen

import rasterio
from rasterio.shutil import copy
from rasterio.warp import transform_bounds
from rasterio.windows import from_bounds

from merit_api.dem import validate_grid, validate_source
from merit_api.models import MRDEM_MAX_COMPRESSION_ERROR_M

SOURCE = "https://canelevation-dem.s3.ca-central-1.amazonaws.com/mrdem-30/mrdem-30-dtm.tif"
DEFAULT_BBOX = (-82.0, 43.0, -51.0, 63.0)
DEFAULT_OUTPUT = "/data/mrdem/quebec-dtm.tif"
OPTIONS = {
    "COMPRESS": "LERC_ZSTD",
    "MAX_Z_ERROR": "0.0499",
    "BIGTIFF": "YES",
    "OVERVIEWS": "NONE",
    "NUM_THREADS": "2",
}
RAILWAY_MAX_OUTPUT_BYTES = 4_300_000_000
RAILWAY_HEADROOM_BYTES = 100_000_000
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


def check_output_size(path: Path, max_output_bytes: int | None) -> None:
    size = path.stat().st_size
    if max_output_bytes is not None and size > max_output_bytes:
        raise RuntimeError(f"MRDEM clip is {size:,} bytes; exceeds limit {max_output_bytes:,}")


def prepare(
    source: str,
    output: Path,
    bbox: tuple[float, float, float, float],
    max_output_bytes: int | None = None,
) -> None:
    west, south, east, north = bbox
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError("Expected ordered west south east north bounds in degrees")

    output.parent.mkdir(parents=True, exist_ok=True)
    manifest = output.with_suffix(".json")
    temporary = output.with_suffix(".partial.tif")
    temporary_vrt = output.with_suffix(".partial.vrt")
    temporary_manifest = manifest.with_suffix(".partial.json")
    raster_source = f"/vsicurl/{source}" if source.startswith("https://") else source
    with output.with_suffix(".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        identity = source_identity(source)
        signature = {
            "version": 2,
            "source": source,
            "identity": identity,
            "bbox": list(bbox),
            "options": OPTIONS,
            "max_compression_error_m": MRDEM_MAX_COMPRESSION_ERROR_M,
        }
        if output.exists() and manifest.exists():
            try:
                cached = json.loads(manifest.read_text())
                if cached == {"signature": signature, "output_bytes": output.stat().st_size}:
                    with rasterio.open(output) as dataset:
                        validate_source(dataset)
                    check_output_size(output, max_output_bytes)
                    print(f"MRDEM clip is current: {output}", flush=True)
                    return
            except ValueError, OSError:
                pass
        if (
            max_output_bytes is not None
            and shutil.disk_usage(output.parent).free < max_output_bytes + RAILWAY_HEADROOM_BYTES
        ):
            raise RuntimeError("Insufficient free space for a new MRDEM clip")
        temporary.unlink(missing_ok=True)
        temporary_vrt.unlink(missing_ok=True)
        temporary_manifest.unlink(missing_ok=True)
        try:
            window = source_window(raster_source, bbox)
            print(f"Preparing MRDEM source window {window} into {output}", flush=True)
            command = [
                "gdal_translate",
                "-of",
                "VRT",
                "-srcwin",
                *map(str, window),
                "-mo",
                f"MRDEM_MAX_COMPRESSION_ERROR_M={MRDEM_MAX_COMPRESSION_ERROR_M}",
                raster_source,
                str(temporary_vrt),
            ]
            _ = subprocess.run(
                command,
                check=True,
                env={**os.environ, **GDAL_ENV, "CPL_TMPDIR": str(output.parent)},
            )
            with rasterio.Env(
                **{
                    **GDAL_ENV,
                    "GDAL_CACHEMAX": 128 * 1024 * 1024,
                    "CPL_TMPDIR": str(output.parent),
                }
            ):
                copy(temporary_vrt, temporary, driver="COG", **OPTIONS)
            check_output_size(temporary, max_output_bytes)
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
            temporary_vrt.unlink(missing_ok=True)
            temporary_manifest.unlink(missing_ok=True)


def legacy_inventory(root: Path) -> dict[str, tuple[int, str]]:
    candidates = [
        root / "mosaic/canada_elv.vrt",
        *(root / "canada/elv/cog").glob("*.tif"),
        *(root / "canada/elv/cog").glob("*.tiff"),
    ]
    inventory: dict[str, tuple[int, str]] = {}
    for path in sorted(candidates):
        relative = path.relative_to(root)
        if path.is_symlink() or path.resolve() != root.resolve() / relative:
            raise RuntimeError(f"Refusing symlink in legacy inventory: {relative}")
        if not path.exists():
            continue
        if not path.is_file():
            raise RuntimeError(f"Expected a regular legacy file: {relative}")
        with path.open("rb") as file:
            digest = hashlib.file_digest(file, "sha256").hexdigest()
        inventory[relative.as_posix()] = (path.stat().st_size, digest)
    return inventory


def inventory_digest(inventory: dict[str, tuple[int, str]]) -> str:
    return hashlib.sha256(json.dumps(inventory, sort_keys=True).encode()).hexdigest()


def print_legacy_inventory(root: Path) -> None:
    disk = shutil.disk_usage(root)
    print(f"MRDEM_VOLUME total={disk.total} free={disk.free}", flush=True)
    print(f"MRDEM_VOLUME_ROOT {sorted(path.name for path in root.iterdir())}", flush=True)
    inventory = legacy_inventory(root)
    for name, (size, digest) in inventory.items():
        print(f"MRDEM_LEGACY_FILE {name} {size} {digest}", flush=True)
    print(f"MRDEM_LEGACY_DIGEST {inventory_digest(inventory)}", flush=True)


def remove_verified_legacy(root: Path, expected_digest: str | None) -> None:
    inventory = legacy_inventory(root)
    if not inventory:
        return
    if inventory_digest(inventory) != expected_digest:
        raise RuntimeError("Legacy MERIT inventory does not match the verified rollback digest")
    required_free = RAILWAY_MAX_OUTPUT_BYTES + RAILWAY_HEADROOM_BYTES
    if shutil.disk_usage(root).free + sum(size for size, _ in inventory.values()) < required_free:
        raise RuntimeError(f"Insufficient volume space for MRDEM ({required_free:,} bytes needed)")
    for name in inventory:
        (root / name).unlink()
    print(f"Removed {len(inventory)} verified legacy MERIT files", flush=True)
    if shutil.disk_usage(root).free < required_free:
        raise RuntimeError("Insufficient free space on the MRDEM volume after legacy removal")


def railway_action(action: str) -> None:
    root = Path("/data")
    if action == "inventory":
        print_legacy_inventory(root)
    elif action == "prepare":
        _ = source_identity(SOURCE)
        _ = source_window(f"/vsicurl/{SOURCE}", DEFAULT_BBOX)
        remove_verified_legacy(root, os.getenv("MRDEM_LEGACY_DIGEST"))
        prepare(SOURCE, Path(DEFAULT_OUTPUT), DEFAULT_BBOX, RAILWAY_MAX_OUTPUT_BYTES)
    else:
        raise ValueError(f"Unknown Railway MRDEM preparation action: {action}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--source", default=SOURCE)
    _ = parser.add_argument("--output", type=Path, default=os.getenv("MRDEM_PATH", DEFAULT_OUTPUT))
    _ = parser.add_argument("--bbox", nargs=4, type=float, default=DEFAULT_BBOX)
    _ = parser.add_argument("--max-output-bytes", type=int)
    _ = parser.add_argument("--railway-action", choices=("inventory", "prepare"))
    args = parser.parse_args()
    if args.railway_action:
        railway_action(cast(str, args.railway_action))
        return
    prepare(
        cast(str, args.source),
        cast(Path, args.output),
        cast(tuple[float, float, float, float], tuple(args.bbox)),
        cast(int | None, args.max_output_bytes),
    )


if __name__ == "__main__":
    main()
