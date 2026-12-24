import pytest
from pydantic import ValidationError

from ns_contracts import Extent, GridSpec


def test_origin_must_be_on_lattice():
    with pytest.raises(ValidationError):
        GridSpec(pixel_size_m=5, x_min=84_422, y_max=451_290, width=10, height=10)


def test_covering_is_on_lattice_and_covers(grid):
    assert grid.x_min <= 70_000 and grid.x_max >= 100_000
    assert grid.y_min <= 440_000 and grid.y_max >= 465_000
    GridSpec.model_validate(grid.model_dump())  # round trip passes the lattice check


def test_window_around_and_clipping(grid):
    w = grid.window_around(84_420, 451_290, 1_000)
    assert (w.col_off, w.row_off, w.width, w.height) == (2684, 2542, 400, 400)
    assert grid.contains(w)
    edge = grid.window_around(grid.x_min + 10, grid.y_max - 10, 1_000)
    assert edge.col_off == 0 and edge.row_off == 0


def test_window_outside_grid_raises(grid):
    with pytest.raises(ValueError):
        grid.window_around(0, 0, 100)


def test_extent_snapping():
    e = Extent(x_min=69_420, y_min=436_290, x_max=99_420, y_max=466_290).snapped(10_000)
    assert (e.x_min, e.y_min, e.x_max, e.y_max) == (60_000, 430_000, 100_000, 470_000)
