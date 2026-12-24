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

import hashlib
import io
import json
import math
import threading
from collections import OrderedDict
from functools import lru_cache

import numpy as np
from PIL import Image
from pyproj import Transformer

from ns_contracts.grid import WGS84
from ns_linkbudget import NODATA, geometry, rsrp_from_geometry

from .data import Area, PathLossCache

TILE = 256
# Bump when colours or layer rendering change: part of the ETag and the tile URL (``v``), so browsers
# never reuse tiles cached as immutable under an older style.
STYLE_VERSION = "2"
WEB_MERCATOR = "EPSG:3857"  # XYZ web map tiles (display only; computation stays in the area CRS)
WEB_MERCATOR_HALF = 20037508.342789244
LAYERS = ("best", "rsrp", "margin", "count", "cell")

RSRP_STOPS = [(-130, (49, 54, 149)), (-115, (69, 117, 180)), (-105, (116, 173, 209)), (-95, (254, 224, 144)),
              (-85, (253, 174, 97)), (-75, (244, 109, 67)), (-60, (165, 0, 38))]
MARGIN_STOPS = [(0, (215, 25, 28)), (3, (253, 174, 97)), (6, (255, 255, 191)), (10, (171, 217, 233)),
                (15, (44, 123, 182))]
COUNT_COLOURS = np.array([(0, 0, 0), (44, 123, 182), (171, 217, 233), (255, 255, 191), (253, 174, 97),
                          (215, 25, 28)], dtype=np.uint8)  # 1, 2, 3, 4, 5+ cells


@lru_cache(maxsize=64)
def transformer(src: str, dst: str) -> Transformer:
    """Cached: building a pyproj Transformer costs tens of milliseconds."""
    return Transformer.from_crs(src, dst, always_xy=True)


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
    t = transformer(WEB_MERCATOR, area.crs)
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


def tile_bbox(area: Area, z: int, x: int, y: int) -> tuple[float, float, float, float]:
    """Tile bounds in the area CRS (densified edges, so curved projections are covered)."""
    x0, y0, x1, y1 = tile_bounds(z, x, y)
    t = np.linspace(0, 1, 9)
    ex = np.concatenate([x0 + (x1 - x0) * t, np.full(9, x1), x1 - (x1 - x0) * t, np.full(9, x0)])
    ey = np.concatenate([np.full(9, y0), y0 + (y1 - y0) * t, np.full(9, y1), y1 - (y1 - y0) * t])
    ax, ay = transformer(WEB_MERCATOR, area.crs).transform(ex, ey)
    return float(np.min(ax)), float(np.min(ay)), float(np.max(ax)), float(np.max(ay))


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


def ramp(v: np.ndarray, stops) -> np.ndarray:
    xs = [s[0] for s in stops]
    return np.stack([np.interp(v, xs, [s[1][k] for s in stops]) for k in range(3)], axis=-1).astype(np.uint8)


@lru_cache(maxsize=16)
def _palette(area: Area) -> np.ndarray:
    return np.array([[int(c.colour[k:k + 2], 16) for k in (1, 3, 5)] for c in area.cells] or [[0, 0, 0]], np.uint8)


def colourise(area: Area, layer: str, best: np.ndarray, second: np.ndarray, idx: np.ndarray,
              count: np.ndarray | None = None, alpha: int = 255) -> bytes:
    covered = np.isfinite(best)
    rgb = np.zeros((best.size, 3), np.uint8)
    if layer == "best":
        rgb[covered] = _palette(area)[idx[covered]]
    elif layer in ("rsrp", "cell"):
        rgb[covered] = ramp(best[covered], RSRP_STOPS)
    elif layer == "margin":
        m = np.where(np.isfinite(second), best - second, 99.0)
        rgb[covered] = ramp(m[covered], MARGIN_STOPS)
    elif layer == "count":
        rgb[covered] = COUNT_COLOURS[np.clip(count[covered], 0, 5)]
    a = np.where(covered, alpha, 0).astype(np.uint8)
    img = np.concatenate([rgb, a[:, None]], axis=1).reshape(TILE, TILE, 4)
    buf = io.BytesIO()
    Image.fromarray(img, "RGBA").save(buf, "PNG", optimize=False, compress_level=3)
    return buf.getvalue()


class _LRU:
    def __init__(self, max_items: int):
        self.max_items, self._d, self._lock = max_items, OrderedDict(), threading.Lock()

    def get(self, key):
        with self._lock:
            if key in self._d:
                self._d.move_to_end(key)
                return self._d[key]
        return None

    def put(self, key, value):
        with self._lock:
            self._d[key] = value
            self._d.move_to_end(key)
            while len(self._d) > self.max_items:
                self._d.popitem(last=False)


class TileEngine:
    """Tiles with keys that change only when something affecting the tile changes.

    Key per tile = area + finished sources overlapping the tile (job ids) + operator +
    overrides of those sources' cells (+ cell / threshold for single-cell and count layers).
    A finished job or an edit therefore invalidates only tiles within range of it. The
    composite (strongest, second strongest, cell index) is cached per key, so best / rsrp /
    margin are colourings of one computation. The key doubles as the HTTP ETag.
    """

    def __init__(self, cache: PathLossCache, composites: int = 800, pngs: int = 8000):
        self.cache = cache
        self.composites = _LRU(composites)
        self.pngs = _LRU(pngs)

    def key(self, area: Area, layer: str, z: int, x: int, y: int, mnc: str | None, cell: str | None,
            db: float, overrides: dict | None) -> tuple[str, str, list]:
        if layer not in LAYERS:
            raise ValueError(f"layer must be one of {LAYERS}")
        sources = overlapping(area, tile_bbox(area, z, x, y))
        if layer == "cell":
            if cell not in area.by_key:
                raise KeyError(f"unknown cell {cell}")
            c = area.by_key[cell]
            sources = [s for s in sources if s.job_id == c.source]
            mnc = None
        cell_keys = {area.cells[i].key for s in sources for i in s.cells
                     if (mnc is None or area.cells[i].mnc == mnc) and (layer != "cell" or area.cells[i].key == cell)}
        ov = {k: v for k, v in sorted((overrides or {}).items()) if k in cell_keys}
        base = {"area": area.id, "z": z, "x": x, "y": y, "mnc": mnc, "sources": sorted(s.job_id for s in sources),
                "ov": ov, "cell": cell if layer == "cell" else None, "db": db if layer == "count" else None,
                "count": layer == "count"}
        comp_key = hashlib.sha256(json.dumps(base, sort_keys=True).encode()).hexdigest()
        etag = hashlib.sha256(f"{comp_key}:{layer}:{STYLE_VERSION}".encode()).hexdigest()[:32]
        return comp_key, etag, sources

    def png(self, area: Area, layer: str, z: int, x: int, y: int, mnc: str | None, cell: str | None = None,
            db: float = 6.0, overrides: dict | None = None) -> tuple[str, bytes]:
        comp_key, etag, sources = self.key(area, layer, z, x, y, mnc, cell, db, overrides)
        hit = self.pngs.get(etag)
        if hit is not None:
            return etag, hit
        comp = self.composites.get(comp_key)
        if comp is None:
            px, py = tile_points(area, z, x, y)
            only = area.by_key[cell].index if layer == "cell" else None
            best, second, idx, per_cell = compute(area, self.cache, px, py, None if layer == "cell" else mnc,
                                                  overrides, want_all=(layer == "count"), only_cell=only,
                                                  sources=sources)
            count = None
            if layer == "count":
                count = np.zeros(px.size, np.int32)
                for where, v in per_cell.values():
                    count[where] += (v >= best[where] - db)
            # compact copy for the cache (~0.4 MB per tile): float16 is ample for colouring
            comp = (best.astype(np.float16), second.astype(np.float16),
                    idx.astype(np.int16 if len(area.cells) < 32767 else np.int32), count)
            self.composites.put(comp_key, comp)
        data = colourise(area, layer, *comp)
        self.pngs.put(etag, data)
        return etag, data


def render(area: Area, cache: PathLossCache, layer: str, z: int, x: int, y: int, mnc: str | None,
           cell: str | None = None, db: float = 6.0, overrides: dict | None = None) -> bytes:
    """One-off render (no caching)."""
    return TileEngine(cache, 1, 1).png(area, layer, z, x, y, mnc, cell, db, overrides)[1]


def point(area: Area, cache: PathLossCache, lon: float, lat: float, mnc: str | None,
          overrides: dict | None = None, limit: int = 15) -> dict:
    """All cells' RSRP at one position, strongest first."""
    t = transformer(WGS84, area.crs)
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
