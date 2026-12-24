"""Spatial reference, world wide.

- Points (sites, measurements, hypotheses, evidence) are always WGS84 lon/lat
  (EPSG:4326): the common language of GPS, operators and other countries.
- Grids and extents are in a projected, metric CRS that is stated explicitly
  (``crs: "EPSG:<code>"``). No CRS is built in: the analysis CRS of a case comes
  from its terrain dataset (``geodata.analysis_crs``): the dataset's own CRS when
  it is projected, else the UTM zone of the case. Transformations (pyproj with
  official grids) live in the geodata library, not in the contracts, which stay
  dependency-free.
- Heights of antennas and receivers are above ground; terrain views state their
  vertical datum.
"""

from __future__ import annotations

import math
from typing import Annotated

from pydantic import Field, PositiveFloat, PositiveInt, StringConstraints, model_validator

from .base import Contract

WGS84 = "EPSG:4326"
_EPS = 1e-6

Crs = Annotated[str, StringConstraints(pattern=r"^EPSG:\d{4,6}$")]
"""CRS as EPSG code. Grids and extents must use a projected CRS with metre units."""


def utm_epsg(lat: float, lon: float) -> str:
    """WGS84 / UTM zone EPSG code for a position (no Norway/Svalbard exceptions)."""
    if not -80.0 <= lat <= 84.0:
        raise ValueError("UTM is defined for -80..84 degrees latitude; use a polar CRS")
    zone = min(60, int((lon + 180.0) // 6.0) + 1)
    return f"EPSG:{(32600 if lat >= 0 else 32700) + zone}"


class Position(Contract):
    """WGS84 (EPSG:4326) longitude/latitude in degrees."""

    lon: float = Field(ge=-180.0, le=180.0)
    lat: float = Field(ge=-90.0, le=90.0)
    accuracy_m: float | None = Field(default=None, ge=0, description="horizontal 1-sigma, if known")


def _on_lattice(value: float, step: float) -> bool:
    q = value / step
    return abs(q - round(q)) < _EPS


class Window(Contract):
    """Sub-rectangle of a GridSpec, in pixels."""

    col_off: int = Field(ge=0)
    row_off: int = Field(ge=0)
    width: PositiveInt
    height: PositiveInt


class GridSpec(Contract):
    """North-up raster grid in a projected metric CRS. ``x_min``/``y_max`` are pixel edges.

    The origin must lie on the lattice of its CRS (a multiple of the pixel size),
    so two grids in the same CRS with the same pixel size align pixel for pixel.
    """

    crs: Crs
    pixel_size_m: PositiveFloat
    x_min: float
    y_max: float
    width: PositiveInt
    height: PositiveInt

    @model_validator(mode="after")
    def _check_lattice(self) -> "GridSpec":
        for name in ("x_min", "y_max"):
            if not _on_lattice(getattr(self, name), self.pixel_size_m):
                raise ValueError(f"{name} must be a multiple of pixel_size_m (global lattice)")
        return self

    @property
    def x_max(self) -> float:
        return self.x_min + self.width * self.pixel_size_m

    @property
    def y_min(self) -> float:
        return self.y_max - self.height * self.pixel_size_m

    def contains(self, window: Window) -> bool:
        return (
            window.col_off + window.width <= self.width
            and window.row_off + window.height <= self.height
        )

    def window_around(self, x: float, y: float, radius_m: float) -> Window:
        """Smallest window covering the square ``x ± r, y ± r`` (coordinates in ``self.crs``), clipped."""
        p = self.pixel_size_m
        c0 = max(0, math.floor((x - radius_m - self.x_min) / p))
        c1 = min(self.width, math.ceil((x + radius_m - self.x_min) / p))
        r0 = max(0, math.floor((self.y_max - (y + radius_m)) / p))
        r1 = min(self.height, math.ceil((self.y_max - (y - radius_m)) / p))
        if c1 <= c0 or r1 <= r0:
            raise ValueError("area does not intersect the grid")
        return Window(col_off=c0, row_off=r0, width=c1 - c0, height=r1 - r0)

    @classmethod
    def covering(cls, crs: str, x_min: float, y_min: float, x_max: float, y_max: float, pixel_size_m: float) -> "GridSpec":
        """Grid on the lattice of ``crs`` that covers the given bounding box (in ``crs``)."""
        p = pixel_size_m
        gx0 = math.floor(x_min / p) * p
        gy1 = math.ceil(y_max / p) * p
        w = math.ceil((x_max - gx0) / p)
        h = math.ceil((gy1 - y_min) / p)
        return cls(crs=crs, pixel_size_m=p, x_min=gx0, y_max=gy1, width=w, height=h)


class Extent(Contract):
    """Bounding box in a projected metric CRS."""

    crs: Crs
    x_min: float
    y_min: float
    x_max: float
    y_max: float

    @model_validator(mode="after")
    def _check_order(self) -> "Extent":
        if self.x_max <= self.x_min or self.y_max <= self.y_min:
            raise ValueError("extent must have x_max > x_min and y_max > y_min")
        return self

    def covers(self, other: "Extent") -> bool:
        if other.crs != self.crs:
            raise ValueError("extents in different CRS; transform first")
        return (other.x_min >= self.x_min and other.y_min >= self.y_min
                and other.x_max <= self.x_max and other.y_max <= self.y_max)

    def snapped(self, step_m: float) -> "Extent":
        """Grow outward to multiples of ``step_m`` (tile lattice), so nearby jobs share views."""
        return Extent(
            crs=self.crs,
            x_min=math.floor(self.x_min / step_m) * step_m,
            y_min=math.floor(self.y_min / step_m) * step_m,
            x_max=math.ceil(self.x_max / step_m) * step_m,
            y_max=math.ceil(self.y_max / step_m) * step_m,
        )

    @classmethod
    def around(cls, crs: str, x: float, y: float, radius_m: float) -> "Extent":
        return cls(crs=crs, x_min=x - radius_m, y_min=y - radius_m, x_max=x + radius_m, y_max=y + radius_m)
