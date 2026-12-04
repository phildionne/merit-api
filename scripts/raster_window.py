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
"""

import json
import math
import sys
from collections.abc import Sequence
from typing import NamedTuple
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
    root = ElementTree.parse(path).getroot()
    gt = [float(value) for value in root.findtext("GeoTransform", "").split(",")]
    width = int(root.attrib["rasterXSize"])
    height = int(root.attrib["rasterYSize"])
    if gt[2] != 0 or gt[4] != 0 or gt[1] <= 0 or gt[5] >= 0:
        raise SystemExit(f"{path}: only north-up rasters are supported")
    return Grid(gt[0], gt[1], gt[3], gt[5], width, height)


def overlap(grid: Grid, footprint: Grid, bbox: Sequence[float] = (), halo: int = 0) -> str:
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
    return f"{left} {top} {right - left} {bottom - top}"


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
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
