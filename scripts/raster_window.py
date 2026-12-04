"""Pixel windows for the clip and mosaic scripts.

overlap GRID FOOTPRINT MINX MINY MAXX MAXY
    Prints the overlap window of two north-up grids in the same CRS, including a
    one-pixel halo for mosaic resampling. Prints nothing for zero-area intersections.

valid-window GRID
    Reads gdal_footprint's GeoJSON pixel bounds on stdin and adds the same halo.

identity
    Reports whether gdalinfo JSON on stdin describes a north-up EPSG:4326 grid.

full-grid GRID
    Prints "WIDTH HEIGHT ORIGIN_X ORIGIN_Y PIXEL_WIDTH POSITIVE_PIXEL_HEIGHT".

region-grid REFERENCE MINX MINY MAXX MAXY
    Prints "MINX MINY MAXX MAXY RESX RESY": the grid a full-region clip of REFERENCE
    (gdal_translate -projwin) produces: anchored on the region, with the pixel count rounded
    from REFERENCE's resolution.
"""

import json
import math
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple, cast
from xml.etree import ElementTree


class Grid(NamedTuple):
    origin_x: float
    res_x: float
    origin_y: float
    res_y: float
    width: int
    height: int

    def col(self, x: float) -> float:
        return (x - self.origin_x) / self.res_x

    def row(self, y: float) -> float:
        return (y - self.origin_y) / self.res_y

    def x(self, col: int) -> float:
        return self.origin_x + col * self.res_x

    def y(self, row: int) -> float:
        return self.origin_y + row * self.res_y


def read_grid(path: str) -> Grid:
    if Path(path).suffix == ".vrt":
        root = ElementTree.parse(path).getroot()
        gt = [float(value) for value in root.findtext("GeoTransform", "").split(",")]
        width = int(root.attrib["rasterXSize"])
        height = int(root.attrib["rasterYSize"])
        return north_up_grid(path, gt, width, height)
    result = subprocess.run(["gdalinfo", "-json", path], check=True, capture_output=True, text=True)
    info = cast(dict[str, object], json.loads(result.stdout))
    gt = cast(list[float], info["geoTransform"])
    width, height = cast(list[int], info["size"])
    return north_up_grid(path, gt, width, height)


def north_up_grid(path: str, gt: list[float], width: int, height: int) -> Grid:
    if gt[2] != 0 or gt[4] != 0 or gt[1] <= 0 or gt[5] >= 0:
        raise SystemExit(f"{path}: only north-up rasters are supported")
    return Grid(gt[0], gt[1], gt[3], gt[5], width, height)


def overlap(grid: Grid, footprint: Grid, bbox: list[float] | None = None, halo: int = 0) -> str:
    xmin, ymin = footprint.x(0), footprint.y(footprint.height)
    xmax, ymax = footprint.x(footprint.width), footprint.y(0)
    if bbox and (xmin >= bbox[2] or xmax <= bbox[0] or ymin >= bbox[3] or ymax <= bbox[1]):
        return ""
    left = max(0, math.floor(grid.col(xmin)))
    top = max(0, math.floor(grid.row(ymax)))
    right = min(grid.width, math.ceil(grid.col(xmax)))
    bottom = min(grid.height, math.ceil(grid.row(ymin)))
    return pixel_window(grid, left, top, right, bottom, halo)


def pixel_window(grid: Grid, left: int, top: int, right: int, bottom: int, halo: int) -> str:
    if right <= left or bottom <= top:
        return ""
    left, top = max(0, left - halo), max(0, top - halo)
    right, bottom = min(grid.width, right + halo), min(grid.height, bottom + halo)
    extent = (grid.x(left), grid.y(bottom), grid.x(right), grid.y(top), grid.res_x, -grid.res_y)
    return f"{left} {top} {right - left} {bottom - top} " + " ".join(repr(v) for v in extent)


def region_grid(reference: Grid, bbox: list[float]) -> str:
    min_x, min_y, max_x, max_y = bbox
    width = max_x - min_x
    height = max_y - min_y
    res_x = width / math.floor(width / reference.res_x + 0.5)
    res_y = height / math.floor(height / -reference.res_y + 0.5)
    return " ".join(repr(value) for value in (min_x, min_y, max_x, max_y, res_x, res_y))


def main(argv: list[str]) -> None:
    if len(argv) in (4, 8) and argv[1] == "overlap":
        print(overlap(read_grid(argv[2]), read_grid(argv[3]), list(map(float, argv[4:])), halo=1))
    elif len(argv) == 3 and argv[1] == "full-grid":
        grid = read_grid(argv[2])
        print(grid.width, grid.height, grid.origin_x, grid.origin_y, grid.res_x, -grid.res_y)
    elif len(argv) == 2 and argv[1] == "identity":
        info = json.load(sys.stdin)
        gt = info.get("geoTransform")
        print(
            "yes"
            if info.get("stac", {}).get("proj:epsg") == 4326
            and gt
            and gt[1] > 0
            and gt[5] < 0
            and gt[2] == gt[4] == 0
            else "no"
        )
    elif len(argv) == 3 and argv[1] == "valid-window":
        bounds = json.load(sys.stdin).get("bbox")
        if bounds:
            left, top, right, bottom = map(int, bounds)
            print(pixel_window(read_grid(argv[2]), left, top, right, bottom, halo=1))
    elif len(argv) == 7 and argv[1] == "region-grid":
        print(region_grid(read_grid(argv[2]), [float(value) for value in argv[3:]]))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
