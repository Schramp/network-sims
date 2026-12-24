import pytest
from pydantic import ValidationError

from ns_contracts import Extent, GridSpec, Position, utm_epsg
from ns_contracts.grid import RD_NEW


def test_origin_must_be_on_lattice():
    with pytest.raises(ValidationError):
        GridSpec(crs=RD_NEW, pixel_size_m=5, x_min=84_422, y_max=451_290, width=10, height=10)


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
    e = Extent(crs=RD_NEW, x_min=69_420, y_min=436_290, x_max=99_420, y_max=466_290).snapped(10_000)
    assert (e.x_min, e.y_min, e.x_max, e.y_max) == (60_000, 430_000, 100_000, 470_000)


def test_grid_needs_explicit_epsg_crs():
    with pytest.raises(ValidationError):
        GridSpec(pixel_size_m=5, x_min=0, y_max=0, width=1, height=1)
    with pytest.raises(ValidationError):
        GridSpec(crs="RD", pixel_size_m=5, x_min=0, y_max=0, width=1, height=1)
    GridSpec(crs="EPSG:32631", pixel_size_m=10, x_min=590_000, y_max=5_770_000, width=1, height=1)


def test_extent_covers_requires_same_crs():
    a = Extent.around(RD_NEW, 0, 0, 10)
    assert a.covers(Extent.around(RD_NEW, 0, 0, 5))
    with pytest.raises(ValueError):
        a.covers(Extent.around("EPSG:32631", 0, 0, 5))


@pytest.mark.parametrize(
    "lat, lon, epsg",
    [(52.0454, 4.3584, "EPSG:32631"), (51.5, -0.12, "EPSG:32630"), (-33.9, 151.2, "EPSG:32756"), (0.0, 179.99, "EPSG:32660")],
)
def test_utm_epsg(lat, lon, epsg):
    assert utm_epsg(lat, lon) == epsg


def test_position_bounds():
    Position(lon=4.3584, lat=52.0454, accuracy_m=10)
    with pytest.raises(ValidationError):
        Position(lon=200, lat=0)
