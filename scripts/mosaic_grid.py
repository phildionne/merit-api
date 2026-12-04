"""Rebuild mosaics on their pre-crop grid, including legacy (uncropped) inputs."""

import os
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple
from uuid import uuid4
from xml.etree import ElementTree


class Grid(NamedTuple):
    width: int
    height: int
    x: float
    y: float
    dx: float
    dy: float

    def geometry_vrt(self) -> str:
        return (
            f'<VRTDataset rasterXSize="{self.width}" rasterYSize="{self.height}">'
            f"<GeoTransform>{self.x},{self.dx},0,{self.y},0,{-self.dy}</GeoTransform>"
            '<VRTRasterBand band="1" dataType="Byte"/></VRTDataset>'
        )


def full_grid(path: Path) -> Grid:
    # Unlike gdalinfo -json, VRT serialization retains full geotransform precision.
    vrt = ElementTree.fromstring(
        subprocess.check_output(["gdal_translate", "-q", "-of", "VRT", path, "/vsistdout/"])
    )
    tag = vrt.findtext("Metadata/MDI[@key='MERIT_FULL_GRID']")
    if tag is not None:
        width, height, x, y, dx, dy = tag.split()
        return Grid(int(width), int(height), float(x), float(y), float(dx), float(dy))
    return vrt_grid(vrt)


def vrt_grid(vrt: ElementTree.Element) -> Grid:
    x, dx, rx, y, ry, dy = map(float, vrt.findtext("GeoTransform", "").split(","))
    if rx or ry or dx <= 0 or dy >= 0:
        raise ValueError("expected a north-up raster")
    return Grid(int(vrt.attrib["rasterXSize"]), int(vrt.attrib["rasterYSize"]), x, y, dx, -dy)


def build(output: Path, paths: list[Path]) -> None:
    # Let the installed GDAL apply its normal resolution, union and rounding policy
    # to geometry-only stand-ins for the original tiles. No pixel data is read.
    sources = "\n".join(full_grid(path).geometry_vrt() for path in paths)
    grid = vrt_grid(
        ElementTree.fromstring(
            subprocess.check_output(
                ["gdalbuildvrt", "-q", "-input_file_list", "/vsistdin/", "/vsistdout/"],
                input=sources,
                text=True,
            )
        )
    )
    extent = (grid.x, grid.y - grid.height * grid.dy, grid.x + grid.width * grid.dx, grid.y)
    tmp_path = output.with_name(f".{output.stem}.{uuid4().hex}.vrt")
    try:
        _ = subprocess.run(
            [
                "gdalbuildvrt",
                "-q",
                "-te",
                *map(str, extent),
                "-tr",
                str(grid.dx),
                str(grid.dy),
                tmp_path.name,
                *(os.path.relpath(p, output.parent) for p in paths),
            ],
            cwd=output.parent,
            check=True,
        )
        _ = subprocess.run(["gdalinfo", tmp_path], stdout=subprocess.DEVNULL, check=True)
        _ = tmp_path.replace(output)
    finally:
        tmp_path.unlink(missing_ok=True)


if __name__ == "__main__":
    if sys.argv[1] == "full-grid":
        print(*full_grid(Path(sys.argv[2])))
    else:
        build(Path(sys.argv[1]), [Path(p) for p in sys.argv[2:]])
