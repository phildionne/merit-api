"""Prepare a local, native-grid MRDEM-30 DTM COG."""

import argparse
import fcntl
import hashlib
import json
import math
import os
import re
import resource
import shutil
import signal
import subprocess
import sys
from pathlib import Path
from typing import cast
from urllib.request import Request, urlopen

import rasterio
from rasterio.shutil import copy
from rasterio.warp import transform_bounds
from rasterio.windows import from_bounds

from merit_api.dem import supplement_paths, validate_grid, validate_source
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


def copy_vrt(vrt: Path, output: Path, max_output_bytes: int | None) -> None:
    if max_output_bytes is not None:
        if max_output_bytes <= 0:
            raise ValueError("MRDEM byte limit must be positive")
        soft, hard = resource.getrlimit(resource.RLIMIT_FSIZE)
        limit = max_output_bytes if soft == resource.RLIM_INFINITY else min(soft, max_output_bytes)
        resource.setrlimit(resource.RLIMIT_FSIZE, (limit, hard))
        _ = signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
    with rasterio.Env(
        **{**GDAL_ENV, "GDAL_CACHEMAX": 128 * 1024 * 1024, "CPL_TMPDIR": str(output.parent)}
    ):
        copy(vrt, output, driver="COG", **OPTIONS)


def validate_railway_destination(root: Path, output: Path) -> None:
    expected = root / "mrdem/quebec-dtm.tif"
    if output != expected or Path(os.getenv("MRDEM_PATH", str(expected))) != expected:
        raise RuntimeError("Railway MRDEM destination and reader must use the default volume path")
    validate_destination_files(root, output)


def validate_destination_files(root: Path, output: Path) -> None:
    if root.is_symlink() or not root.is_dir():
        raise RuntimeError("Expected a real mounted data directory")
    for path in (
        output.parent,
        output,
        output.with_suffix(".json"),
        output.with_suffix(".lock"),
        output.with_suffix(".partial.tif"),
        output.with_suffix(".partial.vrt"),
        output.with_suffix(".partial.json"),
    ):
        if path.is_symlink() or path.resolve() != root.resolve() / path.relative_to(root):
            raise RuntimeError(f"Refusing symlink at MRDEM destination: {path}")
        if path.exists() and not (path.is_dir() if path == output.parent else path.is_file()):
            raise RuntimeError(f"Unexpected file type at MRDEM destination: {path}")


def preparation_signature(
    source: str,
    bbox: tuple[float, float, float, float],
    identity: dict[str, str | int | None],
) -> dict[str, object]:
    return {
        "version": 2,
        "source": source,
        "identity": identity,
        "bbox": list(bbox),
        "options": OPTIONS,
        "max_compression_error_m": MRDEM_MAX_COMPRESSION_ERROR_M,
    }


def prepare(
    source: str,
    output: Path,
    bbox: tuple[float, float, float, float],
    max_output_bytes: int | None = None,
    legacy_root: Path | None = None,
    expected_legacy_digest: str | None = None,
    retain_legacy: bool = False,
) -> None:
    west, south, east, north = bbox
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError("Expected ordered west south east north bounds in degrees")
    if max_output_bytes is not None and max_output_bytes <= 0:
        raise ValueError("MRDEM byte limit must be positive")

    if legacy_root is not None:
        validate_railway_destination(legacy_root, output)
    output.parent.mkdir(parents=True, exist_ok=True)
    manifest = output.with_suffix(".json")
    temporary = output.with_suffix(".partial.tif")
    temporary_vrt = output.with_suffix(".partial.vrt")
    temporary_manifest = manifest.with_suffix(".partial.json")
    raster_source = f"/vsicurl/{source}" if source.startswith("https://") else source
    lock_fd = os.open(output.with_suffix(".lock"), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "r+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if legacy_root is not None:
            validate_railway_destination(legacy_root, output)
        identity = source_identity(source)
        signature = preparation_signature(source, bbox, identity)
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
        temporary.unlink(missing_ok=True)
        temporary_vrt.unlink(missing_ok=True)
        temporary_manifest.unlink(missing_ok=True)
        try:
            window = source_window(raster_source, bbox)
            if legacy_root is not None and not retain_legacy:
                remove_verified_legacy(legacy_root, expected_legacy_digest)
            if max_output_bytes is not None:
                available = shutil.disk_usage(output.parent).free - RAILWAY_HEADROOM_BYTES
                if retain_legacy:
                    max_output_bytes = min(max_output_bytes, available)
                    if max_output_bytes <= 0:
                        raise RuntimeError("Insufficient free space to retain legacy MERIT files")
                    print(
                        f"Retaining legacy MERIT files; MRDEM byte limit {max_output_bytes:,}",
                        flush=True,
                    )
                elif available < max_output_bytes:
                    raise RuntimeError("Insufficient free space for a new MRDEM clip")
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
            writer = [
                sys.executable,
                str(Path(__file__).resolve()),
                "--copy-vrt",
                str(temporary_vrt),
                "--output",
                str(temporary),
            ]
            if max_output_bytes is not None:
                writer.extend(["--max-output-bytes", str(max_output_bytes)])
            try:
                _ = subprocess.run(writer, check=True)
            except subprocess.CalledProcessError as exc:
                size = temporary.stat().st_size if temporary.exists() else 0
                raise RuntimeError(
                    f"MRDEM COG writer failed (partial {size:,} bytes; byte limit {max_output_bytes})"
                ) from exc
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
        if path.stat().st_dev != root.stat().st_dev:
            raise RuntimeError(f"Legacy file is on another filesystem: {relative}")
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


def remove_verified_legacy(
    root: Path,
    expected_digest: str | None,
    *,
    required_free: int = RAILWAY_MAX_OUTPUT_BYTES + RAILWAY_HEADROOM_BYTES,
) -> None:
    inventory = legacy_inventory(root)
    if not inventory:
        return
    if inventory_digest(inventory) != expected_digest:
        raise RuntimeError("Legacy MERIT inventory does not match the verified rollback digest")
    reclaimable = 0
    for name in inventory:
        stat = (root / name).stat()
        if stat.st_nlink == 1:
            reclaimable += stat.st_blocks * 512
    if shutil.disk_usage(root).free + reclaimable < required_free:
        raise RuntimeError(f"Insufficient volume space for MRDEM ({required_free:,} bytes needed)")
    for name in inventory:
        (root / name).unlink()
    removed_bytes = sum(size for size, _ in inventory.values())
    print(
        f"Removed {len(inventory)} verified legacy MERIT files ({removed_bytes} bytes), digest={expected_digest}",
        flush=True,
    )
    if shutil.disk_usage(root).free < required_free:
        raise RuntimeError("Insufficient free space on the MRDEM volume after legacy removal")


def purge_legacy(root: Path, expected_digest: str | None) -> None:
    if not expected_digest:
        raise RuntimeError("Legacy purge requires the approved inventory digest")
    output = root / "mrdem/quebec-dtm.tif"
    validate_railway_destination(root, output)
    lock_fd = os.open(output.with_suffix(".lock"), os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(lock_fd, "r") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        validate_railway_destination(root, output)
        manifest = json.loads(output.with_suffix(".json").read_text())
        signature = manifest.get("signature") if isinstance(manifest, dict) else None
        identity = signature.get("identity") if isinstance(signature, dict) else None
        if not isinstance(identity, dict) or not identity.get("etag"):
            raise RuntimeError("Published MRDEM manifest lacks remote source identity")
        if signature != preparation_signature(SOURCE, DEFAULT_BBOX, identity):
            raise RuntimeError(
                "Published MRDEM manifest does not match Railway preparation settings"
            )
        if manifest.get("output_bytes") != output.stat().st_size:
            raise RuntimeError("Published MRDEM size does not match its manifest")
        with rasterio.open(output) as dataset:
            validate_source(dataset)
        before = shutil.disk_usage(root)
        print(f"MRDEM_PURGE_BEFORE total={before.total} free={before.free}", flush=True)
        remove_verified_legacy(root, expected_digest, required_free=0)
        if legacy_inventory(root):
            raise RuntimeError("Legacy MERIT files remain after purge")
        print_legacy_inventory(root)


def load_region(selection: str) -> tuple[str, tuple[float, float, float, float]]:
    path = Path(selection)
    if re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", selection):
        path = Path(__file__).with_name("regions") / f"{selection}.json"
    elif not path.is_absolute() or path.suffix != ".json":
        raise ValueError("Expected a bundled MRDEM region name or an absolute JSON manifest path")
    data = json.loads(path.read_text())
    if not isinstance(data, dict) or set(data) != {"region", "bbox"}:
        raise ValueError("Expected MRDEM region manifest fields 'region' and 'bbox'")
    name = data["region"]
    bounds = data["bbox"]
    if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)*", name):
        raise ValueError(
            "Expected an MRDEM region identifier with lowercase letters, digits or hyphens"
        )
    if (
        not isinstance(bounds, list)
        or len(bounds) != 4
        or not all(type(value) in (int, float) for value in bounds)
    ):
        raise ValueError("Expected four numeric MRDEM bbox coordinates")
    west, south, east, north = cast(tuple[float, float, float, float], tuple(bounds))
    if not (-180 <= west < east <= 180 and -90 <= south < north <= 90):
        raise ValueError("Expected ordered west south east north bounds in degrees")
    return name, (west, south, east, north)


def prepare_region(root: Path, selection: str, max_output_bytes: int) -> None:
    name, bbox = load_region(selection)
    primary = root / "mrdem/quebec-dtm.tif"
    validate_railway_destination(root, primary)
    output = root / "mrdem" / f"{name}-dtm.tif"
    if output == primary:
        raise ValueError("A supplemental region cannot replace the primary MRDEM")
    if not primary.is_file():
        raise RuntimeError("The primary MRDEM must be present before building a supplemental clip")
    validate_destination_files(root, output)
    if any(Path(path).resolve() == output.resolve() for path in supplement_paths()):
        raise RuntimeError("Remove the build target from MRDEM_SUPPLEMENT_PATHS before preparation")
    prepare(SOURCE, output, bbox, max_output_bytes)


def railway_action(action: str) -> None:
    root = Path("/data")
    if action == "inventory":
        print_legacy_inventory(root)
    elif action == "purge-legacy":
        purge_legacy(root, os.getenv("MRDEM_LEGACY_DIGEST"))
    elif action == "prepare-region":
        try:
            max_output_bytes = int(os.environ["MRDEM_PREP_MAX_OUTPUT_BYTES"])
        except (KeyError, ValueError) as exc:
            raise ValueError("Set MRDEM_PREP_MAX_OUTPUT_BYTES to an explicit byte limit") from exc
        if not (region := os.getenv("MRDEM_PREP_REGION")):
            raise ValueError("Set MRDEM_PREP_REGION to select a region manifest")
        prepare_region(root, region, max_output_bytes)
    elif action in {"prepare", "prepare-retain"}:
        prepare(
            SOURCE,
            Path(DEFAULT_OUTPUT),
            DEFAULT_BBOX,
            RAILWAY_MAX_OUTPUT_BYTES,
            legacy_root=root,
            expected_legacy_digest=os.getenv("MRDEM_LEGACY_DIGEST"),
            retain_legacy=action == "prepare-retain",
        )
    else:
        raise ValueError(f"Unknown Railway MRDEM preparation action: {action}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    _ = parser.add_argument("--source", default=SOURCE)
    _ = parser.add_argument("--output", type=Path, default=os.getenv("MRDEM_PATH", DEFAULT_OUTPUT))
    _ = parser.add_argument("--bbox", nargs=4, type=float, default=DEFAULT_BBOX)
    _ = parser.add_argument("--max-output-bytes", type=int)
    _ = parser.add_argument(
        "--railway-action",
        choices=("inventory", "prepare", "prepare-retain", "purge-legacy", "prepare-region"),
    )
    _ = parser.add_argument("--copy-vrt", type=Path, help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.copy_vrt:
        copy_vrt(
            cast(Path, args.copy_vrt),
            cast(Path, args.output),
            cast(int | None, args.max_output_bytes),
        )
        return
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
