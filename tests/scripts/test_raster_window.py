import pytest
from scripts.raster_window import Grid, overlap, region_grid

REGION = Grid(origin_x=-74.0, res_x=0.01, origin_y=54.0, res_y=-0.01, width=1200, height=800)


def test_overlap_widens_footprint_to_whole_region_pixels() -> None:
    footprint = Grid(-70.005, 0.01, 50.005, -0.01, 501, 501)

    xoff, yoff, xsize, ysize, *extent = overlap(REGION, footprint).split()

    assert (int(xoff), int(yoff), int(xsize), int(ysize)) == (399, 399, 502, 401)
    assert [float(value) for value in extent] == pytest.approx(
        [-70.01, 46.0, -64.99, 50.01, 0.01, 0.01]
    )


def test_overlap_clamps_to_region_and_skips_zero_area() -> None:
    covering = Grid(-80.0, 0.01, 60.0, -0.01, 3000, 3000)
    touching = Grid(-62.0, 0.01, 50.0, -0.01, 500, 500)
    outside = Grid(-50.0, 0.01, 50.0, -0.01, 500, 500)

    assert overlap(REGION, covering).split()[:4] == ["0", "0", "1200", "800"]
    assert overlap(REGION, touching) == ""
    assert overlap(REGION, outside) == ""


def test_region_grid_anchors_on_region_with_rounded_pixel_count() -> None:
    merit = Grid(
        -75.00041666666667, 0.0008333333333333, 50.000416666666666, -0.0008333333333333, 6001, 6001
    )

    values = [float(value) for value in region_grid(merit, [-82.0, 43.0, -51.0, 63.0]).split()]

    assert values[:4] == [-82.0, 43.0, -51.0, 63.0]
    assert values[4] == 31.0 / 37200
    assert values[5] == 20.0 / 24000
