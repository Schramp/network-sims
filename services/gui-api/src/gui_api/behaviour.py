"""P(serving cell | x) maps from network-behaviour map jobs (nb-mc): tiles and point queries.

A map job writes a multi-band raster (top-K cell indices, their probabilities, remainder,
no-service) plus a JSON with the cell table and the parameter draws. Results are immutable,
so tiles are cached by the browser for good.

Layers
  pml    most likely cell (cell colour), opacity grows with its probability
  pmax   probability of the most likely cell (0–1 ramp): how decisive the location is
  pcell  probability of the selected cell (``cell=<key>``)
  pnone  probability of no service
"""

from __future__ import annotations

import hashlib
import io
import json
import threading
from collections import OrderedDict

import numpy as np
from PIL import Image

from ns_area import local_path
from ns_area.sampling import transformer
from ns_contracts.grid import WGS84

from .tiles import TILE, WEB_MERCATOR, ramp, tile_bounds

P_LAYERS = ("pml", "pmax", "pcell", "pnone")
P_STOPS = [(0.0, (68, 1, 84)), (0.25, (59, 82, 139)), (0.5, (33, 145, 140)), (0.75, (94, 201, 98)),
           (1.0, (253, 231, 37))]  # viridis
STYLE_VERSION = "1"


class BehaviourMap:
    def __init__(self, job_id: str, tif: str, meta: dict):
        import rasterio

        self.job_id = job_id
        self.meta = meta
        with rasterio.open(tif) as ds:
            b = ds.read().astype(np.float32)
            t = ds.transform
            self.crs = ds.crs.to_string()
        self.gt = (t.c, t.a, t.f, t.e)
        k = meta["top_k"]
        self.idx = b[:k].astype(np.int32)
        self.prob = b[k:2 * k]
        self.other, self.none = b[2 * k], b[2 * k + 1]
        self.cells = meta["cells"]
        self.by_key = {c["key"]: c for c in self.cells}
        self.palette = np.array([[int(c["colour"][i:i + 2], 16) for i in (1, 3, 5)] for c in self.cells] or [[0, 0, 0]],
                                np.uint8)

    def info(self) -> dict:
        m = {k: v for k, v in self.meta.items() if k != "draws"}
        m["n_draws"] = len(self.meta.get("draws", []))
        m["job_id"] = self.job_id
        return m

    def sample(self, px: np.ndarray, py: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        x0, dx, y1, dy = self.gt
        col = np.floor((px - x0) / dx).astype(np.int64)
        row = np.floor((py - y1) / dy).astype(np.int64)
        h, w = self.none.shape
        ok = (col >= 0) & (row >= 0) & (col < w) & (row < h)
        return ok, np.where(ok, row, 0), np.where(ok, col, 0)

    def tile(self, layer: str, z: int, x: int, y: int, cell: str | None = None, alpha: int = 255) -> bytes:
        x0, y0, x1, y1 = tile_bounds(z, x, y)
        step = (x1 - x0) / TILE
        mx, my = np.meshgrid(x0 + (np.arange(TILE) + 0.5) * step, y1 - (np.arange(TILE) + 0.5) * step)
        px, py = transformer(WEB_MERCATOR, self.crs).transform(mx.ravel(), my.ravel())
        ok, r, c = self.sample(np.asarray(px), np.asarray(py))
        rgb = np.zeros((ok.size, 3), np.uint8)
        a = np.zeros(ok.size, np.uint8)
        if layer == "pml":
            i, p = self.idx[0, r, c], self.prob[0, r, c]
            good = ok & (i >= 0)
            rgb[good] = self.palette[i[good]]
            a[good] = (60 + 195 * np.clip(p[good], 0, 1)).astype(np.uint8)
        elif layer in ("pmax", "pnone", "pcell"):
            if layer == "pmax":
                v = self.prob[0, r, c]
            elif layer == "pnone":
                v = self.none[r, c]
            else:
                if cell not in self.by_key:
                    raise KeyError(f"unknown cell {cell}")
                gi = self.by_key[cell]["index"]
                v = np.where(self.idx[:, r, c] == gi, self.prob[:, r, c], 0).sum(axis=0)
            good = ok & (v >= (0.005 if layer != "pmax" else 0))
            rgb[good] = ramp(np.clip(v[good], 0, 1), P_STOPS)
            a[good] = alpha
        else:
            raise ValueError(f"layer must be one of {P_LAYERS}")
        img = np.concatenate([rgb, a[:, None]], axis=1).reshape(TILE, TILE, 4)
        buf = io.BytesIO()
        Image.fromarray(img, "RGBA").save(buf, "PNG", compress_level=3)
        return buf.getvalue()

    def point(self, lon: float, lat: float) -> dict:
        x, y = transformer(WGS84, self.crs).transform(lon, lat)
        ok, r, c = self.sample(np.array([x]), np.array([y]))
        if not ok[0]:
            return {"inside": False, "cells": []}
        rows = []
        for j in range(self.idx.shape[0]):
            i = int(self.idx[j, r[0], c[0]])
            if i >= 0:
                cell = self.cells[i]
                rows.append({"key": cell["key"], "p": round(float(self.prob[j, r[0], c[0]]), 4),
                             "colour": cell["colour"], "arfcn": cell["arfcn"]})
        return {"inside": True, "cells": rows, "p_other": round(float(self.other[r[0], c[0]]), 4),
                "p_none": round(float(self.none[r[0], c[0]]), 4)}


class BehaviourStore:
    """Map jobs by id (loaded once: results are immutable)."""

    def __init__(self, orch, max_items: int = 20):
        self.orch = orch
        self.max_items = max_items
        self._d: OrderedDict[str, BehaviourMap] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, job_id: str) -> BehaviourMap:
        with self._lock:
            if job_id in self._d:
                self._d.move_to_end(job_id)
                return self._d[job_id]
        st = self.orch.job(job_id)
        if st.get("status") != "done":
            raise LookupError(f"job {job_id} is {st.get('status')}")
        arts = st["result"]["artefacts"]
        tif = next(a for a in arts if a["uri"].endswith(".tif"))
        js = next(a for a in arts if a["uri"].endswith(".json"))
        with open(local_path(js["uri"])) as f:
            meta = json.load(f)
        if "top_k" not in meta:
            raise LookupError(f"job {job_id} is not a network-behaviour map")
        bm = BehaviourMap(job_id, local_path(tif["uri"]), meta)
        with self._lock:
            self._d[job_id] = bm
            while len(self._d) > self.max_items:
                self._d.popitem(last=False)
        return bm


def etag(job_id: str, layer: str, z: int, x: int, y: int, cell: str | None) -> str:
    return hashlib.sha256(f"{job_id}:{layer}:{z}/{x}/{y}:{cell}:{STYLE_VERSION}".encode()).hexdigest()[:32]
