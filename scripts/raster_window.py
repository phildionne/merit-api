"""Pixel windows for the clip and mosaic scripts.

overlap GRID FOOTPRINT
    Prints "XOFF YOFF XSIZE YSIZE MINX MINY MAXX MAXY RESX RESY": the window of GRID covered by
    FOOTPRINT's extent, widened to whole GRID pixels, with its extent and GRID's resolution. Prints nothing when they do not overlap. Both rasters must share a
    CRS and be north-up.

region-grid REFERENCE MINX MINY MAXX MAXY
    Prints "MINX MINY MAXX MAXY RESX RESY": the grid a full-region clip of REFERENCE
    (gdal_translate -projwin) produces: anchored on the region, with the pixel count rounded
    from REFERENCE's resolution.
"""

import json
import math
import subprocess
import sys
from typing import NamedTuple, cast

EPSILON = 1e-6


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
    result = subprocess.run(["gdalinfo", "-json", path], check=True, capture_output=True, text=True)
    info = cast(dict[str, object], json.loads(result.stdout))
    gt = cast(list[float], info["geoTransform"])
    width, height = cast(list[int], info["size"])
    if gt[2] != 0 or gt[4] != 0 or gt[1] <= 0 or gt[5] >= 0:
        raise SystemExit(f"{path}: only north-up rasters are supported")
    return Grid(gt[0], gt[1], gt[3], gt[5], width, height)


def overlap(grid: Grid, footprint: Grid) -> str:
    left = max(0, math.floor(grid.col(footprint.x(0)) + EPSILON))
    top = max(0, math.floor(grid.row(footprint.y(0)) + EPSILON))
    right = min(grid.width, math.ceil(grid.col(footprint.x(footprint.width)) - EPSILON))
    bottom = min(grid.height, math.ceil(grid.row(footprint.y(footprint.height)) - EPSILON))
    if right <= left or bottom <= top:
        return ""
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
    if len(argv) == 4 and argv[1] == "overlap":
        print(overlap(read_grid(argv[2]), read_grid(argv[3])))
    elif len(argv) == 7 and argv[1] == "region-grid":
        print(region_grid(read_grid(argv[2]), [float(value) for value in argv[3:]]))
    else:
        raise SystemExit(__doc__)


if __name__ == "__main__":
    main(sys.argv)
