"""Area data for the UI: cells, sources and their path loss, loaded from orchestrator + results store.

An area's propagation jobs produce isotropic path loss per radio source (one COG per job,
on the job's own lattice-snapped grid). Everything shown in the UI is derived from those
rasters plus the cells' link-budget parameters, so changing azimuth, tilt or power never
needs a new simulation.
"""

from __future__ import annotations

import colorsys
import hashlib
import threading
import time
from collections import OrderedDict
from dataclasses import dataclass, field, replace
from typing import Callable, Protocol

import numpy as np
from pyproj import Transformer

from ns_contracts import Cell
from ns_contracts.grid import WGS84
from ns_linkbudget import NODATA, Antenna

LINK_BUDGET_FIELDS = ("azimuth_deg", "tilt_deg", "rs_power_dbm")  # editable without a new simulation


class Orchestrator(Protocol):
    def area(self, area_id: str) -> dict: ...
    def manifest(self, area_id: str) -> list[dict]: ...


@dataclass(frozen=True)
class CellInfo:
    index: int
    key: str
    mnc: str
    cell: Cell
    antenna: Antenna
    source: str  # job id
    x: float
    y: float
    lon: float
    lat: float
    colour: str


@dataclass
class Source:
    job_id: str
    x: float
    y: float
    path: str | None  # local path of the path loss COG; None while the job is not done
    cells: list[int] = field(default_factory=list)


def colour(key: str) -> str:
    """Colour of a cell, derived from its key: the same cell has the same colour in every area and
    view (same scheme as tools/area_rsrp)."""
    i = int(hashlib.sha256(key.encode()).hexdigest()[:8], 16)
    h = (i * 0.618033988749895) % 1.0
    s = 0.65 + 0.35 * ((i * 7) % 3) / 2
    v = 0.95 - 0.25 * ((i * 5) % 2)
    r, g, b = colorsys.hsv_to_rgb(h, s, v)
    return "#%02x%02x%02x" % (int(r * 255), int(g * 255), int(b * 255))


def local_path(uri: str) -> str:
    if not uri.startswith("file://"):
        raise ValueError(f"only file:// artefacts are supported, got {uri}")
    return uri[len("file://"):]


class Area:
    def __init__(self, status: dict, manifest: list[dict]):
        self.id = status["area_id"]
        self.name = status["name"]
        self.plan = status["plan"]
        self.params = status.get("params") or {}
        self.jobs = status.get("jobs", {})
        self.crs = self.plan["analysis_crs"]
        self.range_m = float(self.params.get("max_range_m", 15_000))
        self.rx_height_m = float(self.params.get("receiver_height_m", 1.5))
        self.complete = not (set(self.jobs) - {"done", "failed", "cancelled"})
        to_ll = Transformer.from_crs(self.crs, WGS84, always_xy=True)  # once per area load
        self.cells: list[CellInfo] = []
        self.sources: dict[str, Source] = {}
        for entry in sorted(manifest, key=lambda e: e["job_id"]):
            src = entry["source"]
            path = None
            if entry["status"] == "done" and entry.get("result"):
                path = local_path(entry["result"]["artefacts"][0]["uri"])
            s = Source(entry["job_id"], src["x"], src["y"], path)
            self.sources[s.job_id] = s
            lon, lat = to_ll.transform(src["x"], src["y"])
            for cj in entry["cells"]:
                c = Cell.model_validate(cj)
                i = len(self.cells)
                self.cells.append(CellInfo(
                    index=i, key=f"{c.id.mcc}-{c.id.mnc}-{c.id.eci}", mnc=c.id.mnc, cell=c,
                    antenna=Antenna.from_cell(c), source=s.job_id, x=src["x"], y=src["y"],
                    lon=lon, lat=lat, colour=colour(f"{c.id.mcc}-{c.id.mnc}-{c.id.eci}")))
                s.cells.append(i)
        self.by_key = {c.key: c for c in self.cells}
        self.operators = sorted({c.mnc for c in self.cells})

    def antennas(self, overrides: dict[str, dict] | None) -> list[Antenna]:
        """Antenna per cell index, with link-budget overrides applied."""
        out = [c.antenna for c in self.cells]
        for key, ov in (overrides or {}).items():
            c = self.by_key.get(key)
            if c is not None:
                out[c.index] = replace(c.antenna, **{k: float(v) for k, v in ov.items() if k in LINK_BUDGET_FIELDS})
        return out


class PathLossCache:
    """LRU of path loss arrays per source (a 5 km / 25 m source is ~0.6 MB)."""

    def __init__(self, max_items: int = 1500, reader: Callable[[str], tuple[np.ndarray, tuple]] | None = None):
        self.max_items = max_items
        self.reader = reader or read_cog
        self._d: OrderedDict[str, tuple[np.ndarray, tuple]] = OrderedDict()
        self._lock = threading.Lock()

    def get(self, path: str) -> tuple[np.ndarray, tuple]:
        with self._lock:
            if path in self._d:
                self._d.move_to_end(path)
                return self._d[path]
        value = self.reader(path)
        with self._lock:
            self._d[path] = value
            while len(self._d) > self.max_items:
                self._d.popitem(last=False)
        return value


def read_cog(path: str) -> tuple[np.ndarray, tuple]:
    import rasterio

    with rasterio.open(path) as ds:
        a = ds.read(1).astype(np.float32)
        t = ds.transform
        gt = (t.c, t.a, t.b, t.f, t.d, t.e)
        nd = ds.nodata
    if nd is not None and nd != NODATA:
        a[a == nd] = NODATA
    return a, gt


class AreaStore:
    """Areas by id; incomplete areas are reloaded after ``ttl_s`` so new results appear."""

    def __init__(self, orch: Orchestrator, ttl_s: float = 30.0):
        self.orch = orch
        self.ttl_s = ttl_s
        self._d: dict[str, tuple[float, Area]] = {}
        self._lock = threading.Lock()

    def get(self, area_id: str) -> Area:
        with self._lock:
            hit = self._d.get(area_id)
        if hit and (hit[1].complete or time.monotonic() - hit[0] < self.ttl_s):
            return hit[1]
        area = Area(self.orch.area(area_id), self.orch.manifest(area_id))
        with self._lock:
            self._d[area_id] = (time.monotonic(), area)
        return area
