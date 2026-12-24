"""Spatial reference: RD New (EPSG:28992), heights NAP, one global lattice."""

from __future__ import annotations

import math
from typing import Literal

from pydantic import Field, PositiveFloat, PositiveInt, model_validator

from .base import Contract

RD_NEW = "EPSG:28992"
_EPS = 1e-6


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
    """North-up raster grid in RD New. ``x_min``/``y_max`` are pixel edges.

    The origin must lie on the global lattice (a multiple of the pixel size), so
    two grids with the same pixel size always align pixel for pixel.
    """

    crs: Literal["EPSG:28992"] = RD_NEW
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
        """Smallest window covering the square ``x ± r, y ± r``, clipped to the grid."""
        p = self.pixel_size_m
        c0 = max(0, math.floor((x - radius_m - self.x_min) / p))
        c1 = min(self.width, math.ceil((x + radius_m - self.x_min) / p))
        r0 = max(0, math.floor((self.y_max - (y + radius_m)) / p))
        r1 = min(self.height, math.ceil((self.y_max - (y - radius_m)) / p))
        if c1 <= c0 or r1 <= r0:
            raise ValueError("area does not intersect the grid")
        return Window(col_off=c0, row_off=r0, width=c1 - c0, height=r1 - r0)

    @classmethod
    def covering(cls, x_min: float, y_min: float, x_max: float, y_max: float, pixel_size_m: float) -> "GridSpec":
        """Grid on the global lattice that covers the given RD bounding box."""
        p = pixel_size_m
        gx0 = math.floor(x_min / p) * p
        gy1 = math.ceil(y_max / p) * p
        w = math.ceil((x_max - gx0) / p)
        h = math.ceil((gy1 - y_min) / p)
        return cls(pixel_size_m=p, x_min=gx0, y_max=gy1, width=w, height=h)


class Extent(Contract):
    """Bounding box in RD New (metres)."""

    crs: Literal["EPSG:28992"] = RD_NEW
    x_min: float
    y_min: float
    x_max: float
    y_max: float

    @model_validator(mode="after")
    def _check_order(self) -> "Extent":
        if self.x_max <= self.x_min or self.y_max <= self.y_min:
            raise ValueError("extent must have x_max > x_min and y_max > y_min")
        return self

    def snapped(self, step_m: float) -> "Extent":
        """Grow outward to multiples of ``step_m`` (tile lattice), so nearby jobs share views."""
        return Extent(
            x_min=math.floor(self.x_min / step_m) * step_m,
            y_min=math.floor(self.y_min / step_m) * step_m,
            x_max=math.ceil(self.x_max / step_m) * step_m,
            y_max=math.ceil(self.y_max / step_m) * step_m,
        )

    @classmethod
    def around(cls, x: float, y: float, radius_m: float) -> "Extent":
        return cls(x_min=x - radius_m, y_min=y - radius_m, x_max=x + radius_m, y_max=y + radius_m)
