#!/usr/bin/env python3
"""RSRP step for an area simulation, plus map-viewer assets.

For every finished propagation job of an area (orchestrator manifest), apply the shared
link budget (``ns_linkbudget``) to the isotropic path loss for each cell the job serves:

    out/cells/<mcc>-<mnc>-<eci>.tif      RSRP (dBm) of one cell on its job window (COG, float32)
    out/composite-<mnc>.tif              area grid, per operator: band 1 strongest cell index,
                                         band 2 strongest RSRP, band 3 margin to the 2nd strongest (dB)
    out/cells.json                       index -> cell (id, site, band, azimuth, colour)
    out/viewer/                          static MapLibre viewer (PNG overlays in EPSG:3857)

"Strongest cell" is the cell with the highest RSRP of one operator: a phone only camps on
its own operator's network. It is not yet P(serving cell | x): cell-selection behaviour,
fading and uncertainty belong to the network-behaviour component.

Runs where the results store is mounted at the same path the artefact URIs name
(file:///data/results/...), e.g. in the geodata image on the compose network:

    python3 area_rsrp.py --orchestrator http://orchestrator:8000 --area sha256:... --out /data/results/areas/<hex>
"""

from __future__ import annotations

import argparse
import colorsys
import json
import math
import shutil
import urllib.request
from pathlib import Path

import numpy as np
from osgeo import gdal, osr

from ns_contracts import Cell, GridSpec
from ns_linkbudget import NODATA, Antenna, rsrp_grid

gdal.UseExceptions()
COG = ["COMPRESS=DEFLATE", "PREDICTOR=2", "BLOCKSIZE=256"]
NO_CELL = -1


def get(url: str):
    with urllib.request.urlopen(url, timeout=120) as r:
        return json.load(r)


def local_path(uri: str) -> str:
    if not uri.startswith("file://"):
        raise ValueError(f"only file:// artefacts supported here, got {uri}")
    return uri[len("file://"):]


def cell_key(c: Cell) -> str:
    return f"{c.id.mcc}-{c.id.mnc}-{c.id.eci}"


def colour(key: str) -> tuple[int, int, int]:
    """Colour of a cell derived from its key: the same cell has the same colour in every area."""
    import hashlib

    i = int(hashlib.sha256(key.encode()).hexdigest()[:8], 16)
    h = (i * 0.618033988749895) % 1.0
    s = 0.65 + 0.35 * ((i * 7) % 3) / 2
    v = 0.95 - 0.25 * ((i * 5) % 2)
    r, g, b = colorsys.hsv_to_rgb(h, s, v)
    return int(r * 255), int(g * 255), int(b * 255)


def write_raster(path: Path, bands: list[np.ndarray], gt: tuple, srs_wkt: str, nodata: float, dtype=gdal.GDT_Float32):
    h, w = bands[0].shape
    mem = gdal.GetDriverByName("MEM").Create("", w, h, len(bands), dtype)
    mem.SetGeoTransform(gt)
    mem.SetProjection(srs_wkt)
    for i, b in enumerate(bands, 1):
        band = mem.GetRasterBand(i)
        band.SetNoDataValue(nodata)
        band.WriteArray(b)
    gdal.Translate(str(path), mem, format="COG", creationOptions=COG)


class Composite:
    """Running strongest / second-strongest RSRP per operator on the area grid."""

    def __init__(self, grid: GridSpec):
        self.best = np.full((grid.height, grid.width), -np.inf, dtype=np.float32)
        self.second = np.full_like(self.best, -np.inf)
        self.idx = np.full(self.best.shape, NO_CELL, dtype=np.int32)

    def add(self, r: np.ndarray, index: int, row: int, col: int) -> None:
        h, w = r.shape
        sl = (slice(row, row + h), slice(col, col + w))
        v = np.where(r == NODATA, -np.inf, r).astype(np.float32)
        b, s, i = self.best[sl], self.second[sl], self.idx[sl]
        better = v > b
        s[...] = np.where(better, b, np.maximum(s, v))
        i[...] = np.where(better, index, i)
        b[...] = np.where(better, v, b)

    def bands(self) -> list[np.ndarray]:
        covered = np.isfinite(self.best)
        best = np.where(covered, self.best, NODATA)
        margin = np.where(covered & np.isfinite(self.second), self.best - self.second,
                          np.where(covered, 99.0, NODATA))
        return [self.idx.astype(np.float32), best, margin]


def run(orchestrator: str, area_id: str, out: Path, rx_height_m: float = 1.5) -> dict:
    area = get(f"{orchestrator}/areas/{area_id}")
    grid = GridSpec.model_validate(area["plan"]["grid"])
    manifest = get(f"{orchestrator}/areas/{area_id}/manifest")
    srs = osr.SpatialReference()
    srs.SetFromUserInput(grid.crs)
    wkt = srs.ExportToWkt()
    p = grid.pixel_size_m
    (out / "cells").mkdir(parents=True, exist_ok=True)

    cells_meta: list[dict] = []
    composites: dict[str, Composite] = {}
    missing = 0
    for entry in manifest:
        if entry["status"] != "done":
            missing += len(entry["cells"])
            continue
        art = entry["result"]["artefacts"][0]
        ds = gdal.Open(local_path(art["uri"]))
        pl = ds.GetRasterBand(1).ReadAsArray().astype(np.float64)
        gt = ds.GetGeoTransform()
        col, row = round((gt[0] - grid.x_min) / p), round((grid.y_max - gt[3]) / p)
        src = entry["source"]
        for cj in entry["cells"]:
            c = Cell.model_validate(cj)
            r = rsrp_grid(pl, gt, src["x"], src["y"], Antenna.from_cell(c), rx_height_m=rx_height_m)
            write_raster(out / "cells" / f"{cell_key(c)}.tif", [r], gt, wkt, NODATA)
            index = len(cells_meta)
            cells_meta.append({
                "index": index, "key": cell_key(c), "mcc": c.id.mcc, "mnc": c.id.mnc, "eci": c.id.eci,
                "site_id": c.site_id, "arfcn": c.arfcn, "frequency_mhz": c.frequency_mhz,
                "azimuth_deg": c.azimuth_deg.value, "tilt_deg": c.tilt_deg.value,
                "height_agl_m": c.height_agl_m.value, "rs_power_dbm": c.rs_power_dbm.value,
                "colour": "#%02x%02x%02x" % colour(cell_key(c)), "job_id": entry["job_id"],
                "x": src["x"], "y": src["y"],
            })
            composites.setdefault(c.id.mnc, Composite(grid)).add(r, index, row, col)

    gt_area = (grid.x_min, p, 0.0, grid.y_max, 0.0, -p)
    for mnc, comp in sorted(composites.items()):
        write_raster(out / f"composite-{mnc}.tif", comp.bands(), gt_area, wkt, NODATA)
    (out / "cells.json").write_text(json.dumps({"area_id": area_id, "grid": grid.model_dump(), "cells": cells_meta}))
    summary = {"area_id": area_id, "cells": len(cells_meta), "cells_missing": missing,
               "operators": sorted(composites)}
    viewer_assets(out, grid, cells_meta, sorted(composites), area)
    return summary


# --- viewer assets ------------------------------------------------------------------

RSRP_STOPS = [(-130, (49, 54, 149)), (-115, (69, 117, 180)), (-105, (116, 173, 209)), (-95, (254, 224, 144)),
              (-85, (253, 174, 97)), (-75, (244, 109, 67)), (-60, (165, 0, 38))]


def rsrp_rgb(v: np.ndarray) -> np.ndarray:
    xs = [s[0] for s in RSRP_STOPS]
    return np.stack([np.interp(v, xs, [s[1][k] for s in RSRP_STOPS]) for k in range(3)], axis=-1)


def write_png(path: Path, rgba: np.ndarray) -> None:
    h, w, _ = rgba.shape
    mem = gdal.GetDriverByName("MEM").Create("", w, h, 4, gdal.GDT_Byte)
    for k in range(4):
        mem.GetRasterBand(k + 1).WriteArray(rgba[..., k])
    gdal.GetDriverByName("PNG").CreateCopy(str(path), mem)


def viewer_assets(out: Path, grid: GridSpec, cells: list[dict], operators: list[str], area: dict) -> None:
    vd = out / "viewer"
    vd.mkdir(exist_ok=True)
    palette = np.array([[int(c["colour"][k:k + 2], 16) for k in (1, 3, 5)] for c in cells] or [[0, 0, 0]],
                       dtype=np.uint8)
    layers = {}
    for mnc in operators:
        # Web Mercator, nearest neighbour (indexes must not be blended); pixel ~ area pixel at this latitude.
        merc = gdal.Warp("", str(out / f"composite-{mnc}.tif"), format="MEM", dstSRS="EPSG:3857",
                         resampleAlg="near", xRes=grid.pixel_size_m * 1.6, yRes=grid.pixel_size_m * 1.6,
                         srcNodata=NODATA, dstNodata=NODATA)
        idx = merc.GetRasterBand(1).ReadAsArray()
        best = merc.GetRasterBand(2).ReadAsArray()
        margin = merc.GetRasterBand(3).ReadAsArray()
        covered = (idx >= 0) & (best != NODATA)
        h, w = idx.shape
        ii = np.where(covered, idx, 0).astype(np.int64)

        server = np.zeros((h, w, 4), np.uint8)
        server[..., :3] = palette[ii]
        server[..., 3] = np.where(covered, 200, 0)
        write_png(vd / f"server-{mnc}.png", server)

        heat = np.zeros((h, w, 4), np.uint8)
        heat[..., :3] = rsrp_rgb(np.where(covered, best, -140)).astype(np.uint8)
        heat[..., 3] = np.where(covered, 200, 0)
        write_png(vd / f"rsrp-{mnc}.png", heat)

        # data image for click lookups (opaque: browsers premultiply alpha). code = cell index + 1 (12 bit),
        # R = margin to 2nd strongest (dB, capped 15) << 4 | code >> 8, G = code & 255, B = RSRP + 200.
        if len(cells) >= 4095:
            raise ValueError("data image holds at most 4094 cells")
        data = np.zeros((h, w, 4), np.uint8)
        code = np.where(covered, ii + 1, 0)
        m = np.clip(np.where(covered, np.floor(margin), 0), 0, 15).astype(np.int64)
        data[..., 0] = (m << 4) | (code >> 8)
        data[..., 1] = code & 255
        data[..., 2] = np.clip(np.where(covered, np.round(best) + 200, 0), 0, 255)
        data[..., 3] = 255
        write_png(vd / f"data-{mnc}.png", data)

        gt = merc.GetGeoTransform()
        to_ll = osr.CoordinateTransformation(_srs("EPSG:3857"), _srs("EPSG:4326"))
        x0, y0, x1, y1 = gt[0], gt[3], gt[0] + w * gt[1], gt[3] + h * gt[5]
        corners = [to_ll.TransformPoint(x, y)[:2] for x, y in ((x0, y0), (x1, y0), (x1, y1), (x0, y1))]
        layers[mnc] = {"server": f"server-{mnc}.png", "rsrp": f"rsrp-{mnc}.png", "data": f"data-{mnc}.png",
                       "width": w, "height": h, "corners": corners,
                       "merc": {"x0": x0, "y0": y0, "dx": gt[1], "dy": gt[5]}}

    to_ll = osr.CoordinateTransformation(_srs(grid.crs), _srs("EPSG:4326"))
    features = []
    for c in cells:
        lon, lat = to_ll.TransformPoint(c["x"], c["y"])[:2]
        a = math.radians(c["azimuth_deg"])
        tip = to_ll.TransformPoint(c["x"] + 120 * math.sin(a), c["y"] + 120 * math.cos(a))[:2]
        props = {k: c[k] for k in ("index", "key", "mnc", "site_id", "arfcn", "frequency_mhz", "azimuth_deg",
                                   "tilt_deg", "height_agl_m", "colour")}
        features.append({"type": "Feature", "properties": props,
                         "geometry": {"type": "LineString", "coordinates": [[lon, lat], list(tip)]}})
    (vd / "sectors.geojson").write_text(json.dumps({"type": "FeatureCollection", "features": features}))
    (vd / "cells.json").write_text(json.dumps([
        {k: c[k] for k in ("key", "mnc", "eci", "site_id", "arfcn", "frequency_mhz", "azimuth_deg", "tilt_deg",
                           "height_agl_m", "rs_power_dbm", "colour")} for c in cells]))
    (vd / "viewer.json").write_text(json.dumps({
        "area_id": area["area_id"], "name": area["name"], "plan": area["plan"], "operators": operators,
        "layers": layers,
    }))
    shutil.copy(Path(__file__).parent / "viewer" / "index.html", vd / "index.html")


def _srs(crs: str) -> osr.SpatialReference:
    s = osr.SpatialReference()
    s.SetFromUserInput(crs)
    s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return s


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--orchestrator", default="http://orchestrator:8000")
    ap.add_argument("--area", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--rx-height", type=float, default=1.5)
    a = ap.parse_args()
    print(json.dumps(run(a.orchestrator, a.area, Path(a.out), a.rx_height), indent=1))


if __name__ == "__main__":
    main()
