"""Sampling an area's per-source path loss at points and applying the link budget per cell.

Shared by gui-api (tiles, point queries) and network-behaviour (Monte Carlo).
"""

from __future__ import annotations

from functools import lru_cache

import numpy as np
from pyproj import Transformer

from ns_linkbudget import NODATA, geometry, rsrp_from_geometry

from .area import Area, PathLossCache


@lru_cache(maxsize=64)
def transformer(src: str, dst: str) -> Transformer:
    """Cached: building a pyproj Transformer costs tens of milliseconds."""
    return Transformer.from_crs(src, dst, always_xy=True)


def sample(arr: np.ndarray, gt: tuple, px: np.ndarray, py: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Nearest-pixel path loss at points; returns (indices of points inside, values)."""
    col = np.floor((px - gt[0]) / gt[1]).astype(np.int64)
    row = np.floor((py - gt[3]) / gt[5]).astype(np.int64)
    inside = (col >= 0) & (row >= 0) & (col < arr.shape[1]) & (row < arr.shape[0])
    idx = np.nonzero(inside)[0]
    v = arr[row[idx], col[idx]]
    ok = v != NODATA
    return idx[ok], v[ok]


def overlapping(area: Area, bbox: tuple[float, float, float, float]):
    """Finished sources whose range overlaps a bbox in the area CRS."""
    xmin, ymin, xmax, ymax = bbox
    r = area.range_m
    return [s for s in area.sources.values()
            if s.path is not None and s.x + r >= xmin and s.x - r <= xmax and s.y + r >= ymin and s.y - r <= ymax]


def compute(area: Area, cache: PathLossCache, px: np.ndarray, py: np.ndarray, mnc: str | None,
            overrides: dict | None, want_all: bool = False, only_cell: int | None = None, sources=None):
    """Strongest / second strongest RSRP and cell index at points (optionally per-cell values)."""
    n = px.size
    best = np.full(n, -np.inf, np.float32)
    second = np.full(n, -np.inf, np.float32)
    idx = np.full(n, -1, np.int32)
    per_cell: dict[int, tuple[np.ndarray, np.ndarray]] = {}
    ants = area.antennas(overrides)
    if sources is None:
        sources = overlapping(area, (px.min(), py.min(), px.max(), py.max()))
    for s in sources:
        cells = [i for i in s.cells if (mnc is None or area.cells[i].mnc == mnc)
                 and (only_cell is None or i == only_cell)]
        if not cells:
            continue
        arr, gt = cache.get(s.path)
        where, pl = sample(arr, gt, px, py)
        if where.size == 0:
            continue
        # geometry once per source; sectors differ only in azimuth / tilt / power
        bearing, theta = geometry(px[where] - s.x, py[where] - s.y, ants[cells[0]].height_agl_m, area.rx_height_m)
        for i in cells:
            v = rsrp_from_geometry(pl, ants[i], bearing, theta)
            if want_all:
                per_cell[i] = (where, v)
            b, sec, ix = best[where], second[where], idx[where]
            better = v > b
            second[where] = np.where(better, b, np.maximum(sec, v))
            idx[where] = np.where(better, i, ix)
            best[where] = np.where(better, v, b)
    return best, second, idx, per_cell


def cell_geometry(area: Area, cache: PathLossCache, px: np.ndarray, py: np.ndarray, mnc: str | None,
                  sources=None) -> list[tuple[int, np.ndarray, np.ndarray, np.ndarray, np.ndarray]]:
    """Per cell of operator ``mnc``: (cell index, point indices covered, path loss, bearing, elevation).

    Everything the link budget needs, so callers can apply drawn antenna parameters (azimuth,
    tilt, power) repeatedly without resampling the rasters.
    """
    out = []
    if sources is None:
        sources = overlapping(area, (px.min(), py.min(), px.max(), py.max()))
    for s in sources:
        cells = [i for i in s.cells if mnc is None or area.cells[i].mnc == mnc]
        if not cells:
            continue
        arr, gt = cache.get(s.path)
        where, pl = sample(arr, gt, px, py)
        if where.size == 0:
            continue
        bearing, theta = geometry(px[where] - s.x, py[where] - s.y, area.cells[cells[0]].antenna.height_agl_m,
                                  area.rx_height_m)
        for i in cells:
            out.append((i, where, pl, bearing, theta))
    return out
