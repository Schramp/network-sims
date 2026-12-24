"""Dynamic map tiles (Web Mercator XYZ) and point queries, computed from per-source path loss.

For a tile: pixel centres in EPSG:3857 -> area CRS; every source whose range overlaps the
tile is sampled (nearest pixel of its lattice grid) and the link budget is applied per
cell of the requested operator. Only operator-internal competition: a phone camps on its
own operator's cells.

Layers
  best    strongest cell (cell colour)
  rsrp    strongest RSRP (dBm colour ramp)
  margin  strongest minus second strongest (dB)
  count   number of cells within ``db`` of the strongest
  cell    RSRP of one cell (``cell=<key>``)
"""

from __future__ import annotations

import io
import math

import numpy as np
from PIL import Image
from pyproj import Transformer

from ns_contracts.grid import WGS84
from ns_linkbudget import NODATA, rsrp

from .data import Area, PathLossCache

TILE = 256
WEB_MERCATOR = "EPSG:3857"  # XYZ web map tiles (display only; computation stays in the area CRS)
WEB_MERCATOR_HALF = 20037508.342789244
LAYERS = ("best", "rsrp", "margin", "count", "cell")

RSRP_STOPS = [(-130, (49, 54, 149)), (-115, (69, 117, 180)), (-105, (116, 173, 209)), (-95, (254, 224, 144)),
              (-85, (253, 174, 97)), (-75, (244, 109, 67)), (-60, (165, 0, 38))]
MARGIN_STOPS = [(0, (215, 25, 28)), (3, (253, 174, 97)), (6, (255, 255, 191)), (10, (171, 217, 233)),
                (15, (44, 123, 182))]
COUNT_COLOURS = np.array([(0, 0, 0), (44, 123, 182), (171, 217, 233), (255, 255, 191), (253, 174, 97),
                          (215, 25, 28)], dtype=np.uint8)  # 1, 2, 3, 4, 5+ cells


def tile_bounds(z: int, x: int, y: int) -> tuple[float, float, float, float]:
    size = 2 * WEB_MERCATOR_HALF / (1 << z)
    x0 = -WEB_MERCATOR_HALF + x * size
    y1 = WEB_MERCATOR_HALF - y * size
    return x0, y1 - size, x0 + size, y1


def tile_points(area: Area, z: int, x: int, y: int) -> tuple[np.ndarray, np.ndarray]:
    """Pixel centres of a tile in the area CRS (flattened, row-major)."""
    x0, y0, x1, y1 = tile_bounds(z, x, y)
    step = (x1 - x0) / TILE
    xs = x0 + (np.arange(TILE) + 0.5) * step
    ys = y1 - (np.arange(TILE) + 0.5) * step
    mx, my = np.meshgrid(xs, ys)
    t = Transformer.from_crs(WEB_MERCATOR, area.crs, always_xy=True)
    ax, ay = t.transform(mx.ravel(), my.ravel())
    return np.asarray(ax), np.asarray(ay)


def sample(arr: np.ndarray, gt: tuple, px: np.ndarray, py: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Nearest-pixel path loss at points; returns (indices of points inside, values)."""
    col = np.floor((px - gt[0]) / gt[1]).astype(np.int64)
    row = np.floor((py - gt[3]) / gt[5]).astype(np.int64)
    inside = (col >= 0) & (row >= 0) & (col < arr.shape[1]) & (row < arr.shape[0])
    idx = np.nonzero(inside)[0]
    v = arr[row[idx], col[idx]]
    ok = v != NODATA
    return idx[ok], v[ok]


def compute(area: Area, cache: PathLossCache, px: np.ndarray, py: np.ndarray, mnc: str | None,
            overrides: dict | None, want_all: bool = False, only_cell: int | None = None):
    """Strongest / second strongest RSRP and cell index at points (optionally per-cell values)."""
    n = px.size
    best = np.full(n, -np.inf, np.float32)
    second = np.full(n, -np.inf, np.float32)
    idx = np.full(n, -1, np.int32)
    per_cell: dict[int, tuple[np.ndarray, np.ndarray]] = {}
    ants = area.antennas(overrides)
    xmin, xmax, ymin, ymax = px.min(), px.max(), py.min(), py.max()
    r = area.range_m
    for s in area.sources.values():
        if s.path is None or s.x + r < xmin or s.x - r > xmax or s.y + r < ymin or s.y - r > ymax:
            continue
        cells = [i for i in s.cells if (mnc is None or area.cells[i].mnc == mnc)
                 and (only_cell is None or i == only_cell)]
        if not cells:
            continue
        arr, gt = cache.get(s.path)
        where, pl = sample(arr, gt, px, py)
        if where.size == 0:
            continue
        dx, dy = px[where] - s.x, py[where] - s.y
        for i in cells:
            v = rsrp(pl, ants[i], dx, dy, rx_height_m=area.rx_height_m)
            if want_all:
                per_cell[i] = (where, v)
            b, sec, ix = best[where], second[where], idx[where]
            better = v > b
            second[where] = np.where(better, b, np.maximum(sec, v))
            idx[where] = np.where(better, i, ix)
            best[where] = np.where(better, v, b)
    return best, second, idx, per_cell


def ramp(v: np.ndarray, stops) -> np.ndarray:
    xs = [s[0] for s in stops]
    return np.stack([np.interp(v, xs, [s[1][k] for s in stops]) for k in range(3)], axis=-1).astype(np.uint8)


def render(area: Area, cache: PathLossCache, layer: str, z: int, x: int, y: int, mnc: str | None,
           cell: str | None = None, db: float = 6.0, overrides: dict | None = None, alpha: int = 255) -> bytes:
    if layer not in LAYERS:
        raise ValueError(f"layer must be one of {LAYERS}")
    px, py = tile_points(area, z, x, y)
    only = None
    if layer == "cell":
        if cell not in area.by_key:
            raise KeyError(f"unknown cell {cell}")
        only = area.by_key[cell].index
        mnc = None
    best, second, idx, per_cell = compute(area, cache, px, py, mnc, overrides,
                                          want_all=(layer == "count"), only_cell=only)
    covered = np.isfinite(best)
    rgb = np.zeros((px.size, 3), np.uint8)
    if layer == "best":
        palette = np.array([[int(c.colour[k:k + 2], 16) for k in (1, 3, 5)] for c in area.cells] or [[0, 0, 0]],
                           np.uint8)
        rgb[covered] = palette[idx[covered]]
    elif layer in ("rsrp", "cell"):
        rgb[covered] = ramp(best[covered], RSRP_STOPS)
    elif layer == "margin":
        m = np.where(np.isfinite(second), best - second, 99.0)
        rgb[covered] = ramp(m[covered], MARGIN_STOPS)
    elif layer == "count":
        count = np.zeros(px.size, np.int32)
        for where, v in per_cell.values():
            count[where] += (v >= best[where] - db)
        rgb[covered] = COUNT_COLOURS[np.clip(count[covered], 0, 5)]
    a = np.where(covered, alpha, 0).astype(np.uint8)
    img = np.concatenate([rgb, a[:, None]], axis=1).reshape(TILE, TILE, 4)
    buf = io.BytesIO()
    Image.fromarray(img, "RGBA").save(buf, "PNG", optimize=False, compress_level=3)
    return buf.getvalue()


def point(area: Area, cache: PathLossCache, lon: float, lat: float, mnc: str | None,
          overrides: dict | None = None, limit: int = 15) -> dict:
    """All cells' RSRP at one position, strongest first."""
    t = Transformer.from_crs(WGS84, area.crs, always_xy=True)
    x, y = t.transform(lon, lat)
    px, py = np.array([x]), np.array([y])
    _, _, _, per_cell = compute(area, cache, px, py, mnc, overrides, want_all=True)
    rows = sorted(((float(v[0]), i) for i, (w, v) in per_cell.items() if w.size), reverse=True)
    out = []
    for value, i in rows[:limit]:
        c = area.cells[i]
        out.append({"key": c.key, "index": i, "mnc": c.mnc, "rsrp_dbm": round(value, 1), "colour": c.colour,
                    "site_x": c.x, "site_y": c.y,
                    "distance_m": round(math.hypot(x - c.x, y - c.y)), "arfcn": c.cell.arfcn})
    return {"x": x, "y": y, "crs": area.crs, "cells": out,
            "margin_db": round(rows[0][0] - rows[1][0], 1) if len(rows) > 1 else None}
