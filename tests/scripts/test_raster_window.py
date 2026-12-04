from scripts.raster_window import Grid, overlap

REGION = Grid(origin_x=-74.0, res_x=0.01, origin_y=54.0, res_y=-0.01, width=1200, height=800)


def test_overlap_widens_footprint_to_whole_region_pixels() -> None:
    footprint = Grid(-70.005, 0.01, 50.005, -0.01, 501, 501)

    xoff, yoff, xsize, ysize = overlap(REGION, footprint).split()

    assert (int(xoff), int(yoff), int(xsize), int(ysize)) == (399, 399, 502, 401)


def test_overlap_clamps_to_region_and_skips_zero_area() -> None:
    covering = Grid(-80.0, 0.01, 60.0, -0.01, 3000, 3000)
    touching = Grid(-62.0, 0.01, 50.0, -0.01, 500, 500)
    outside = Grid(-50.0, 0.01, 50.0, -0.01, 500, 500)

    assert overlap(REGION, covering).split()[:4] == ["0", "0", "1200", "800"]
    assert overlap(REGION, touching) == ""
    assert overlap(REGION, outside) == ""
