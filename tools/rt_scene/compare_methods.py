"""Compare antenna-pattern methods for one cell: geometric overlay vs pattern inside the simulator.

Transmission loss TL = path loss - TX antenna gain (dB), on the propagation grid (e.g. 25 m):

  A  P.1812 isotropic path loss - overlay gain      (current method, libs/linkbudget)
  B  P.1812 with the pattern inside crc-covlib       (option tx_antenna; NLOS gain at the clearance angle)
  C  ray-traced isotropic path loss - overlay gain
  D  ray tracing with the pattern applied per ray   (each ray at its own 3D departure direction)

Ray-traced maps (radiomap.py, finer cells) are averaged in linear power over the cells inside each grid
pixel that received rays (outdoor cells; indoor cells get no rays without wall transmission).

    python compare_methods.py --cell cell.json --p1812-iso pl.tif --p1812-ant tl.tif --rt-iso a.npz --rt-sector b.npz \
        --point name=x,y --out result.json

Needs GDAL (osgeo) and numpy; the overlay uses libs/linkbudget.
"""
from __future__ import annotations

import argparse
import json
import math
import pathlib
import sys

import numpy as np
from osgeo import gdal

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2] / "libs" / "linkbudget" / "src"))
from ns_linkbudget import Antenna, NODATA, geometry, pattern_db  # noqa: E402

gdal.UseExceptions()


def read_tif(path):
    ds = gdal.Open(path)
    z = ds.GetRasterBand(1).ReadAsArray().astype(np.float64)
    z[z == NODATA] = np.nan
    return z, ds.GetGeoTransform()


def rt_on_grid(npz_path, gt, shape):
    """Power-average a ray-traced loss map onto the pixels of geotransform gt."""
    r = np.load(npz_path)
    loss, x0, y1, cs = r["loss_db"], float(r["x0"]), float(r["y1"]), float(r["cell_size"])
    ny, nx = loss.shape
    xs = x0 + (np.arange(nx) + 0.5) * cs
    ys = y1 - (np.arange(ny) + 0.5) * cs
    X, Y = np.meshgrid(xs, ys)
    col = np.floor((X - gt[0]) / gt[1]).astype(int)
    row = np.floor((Y - gt[3]) / gt[5]).astype(int)
    ok = np.isfinite(loss) & (col >= 0) & (col < shape[1]) & (row >= 0) & (row < shape[0])
    lin = np.zeros(shape)
    cnt = np.zeros(shape)
    np.add.at(lin, (row[ok], col[ok]), 10 ** (-loss[ok] / 10))
    np.add.at(cnt, (row[ok], col[ok]), 1)
    with np.errstate(divide="ignore", invalid="ignore"):
        out = -10 * np.log10(lin / cnt)
    out[cnt == 0] = np.nan
    covered = np.zeros(shape, dtype=bool)
    inside = (col >= 0) & (col < shape[1]) & (row >= 0) & (row < shape[0])
    covered[row[inside], col[inside]] = True
    out[~covered] = np.nan
    return out, json.loads(str(r["settings"]))


def stats(v):
    v = v[np.isfinite(v)]
    if v.size < 10:
        return None
    q = np.percentile(v, [10, 50, 90])
    return {"n": int(v.size), "p10": round(q[0], 1), "median": round(q[1], 1), "p90": round(q[2], 1),
            "mean": round(float(v.mean()), 1)}


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--cell", required=True)
    ap.add_argument("--p1812-iso", required=True)
    ap.add_argument("--p1812-ant", required=True)
    ap.add_argument("--rt-iso", required=True)
    ap.add_argument("--rt-sector", required=True)
    ap.add_argument("--point", action="append", default=[], help="name=x,y in the grid CRS")
    ap.add_argument("--rx-height", type=float, default=1.5)
    ap.add_argument("--out", required=True)
    ap.add_argument("--tif-dir", help="also write A-D as GeoTIFFs here")
    a = ap.parse_args()

    cell = json.loads(pathlib.Path(a.cell).read_text())
    p = cell["pattern"]
    ant = Antenna(azimuth_deg=cell["azimuth_deg"], tilt_deg=cell["tilt_deg"], height_agl_m=cell["height_agl_m"],
                  rs_power_dbm=cell.get("rs_power_dbm", 0.0), max_gain_dbi=cell["max_gain_dbi"],
                  phi3db_deg=p["phi3db_deg"], theta3db_deg=p["theta3db_deg"], a_max_db=p["a_max_db"], sla_v_db=p["sla_v_db"])
    pl_iso, gt = read_tif(a.p1812_iso)
    tl_ant, gt2 = read_tif(a.p1812_ant)
    assert np.allclose(gt, gt2) and pl_iso.shape == tl_ant.shape, "P.1812 grids differ"
    h, w = pl_iso.shape
    xs = gt[0] + (np.arange(w) + 0.5) * gt[1]
    ys = gt[3] + (np.arange(h) + 0.5) * gt[5]
    dx, dy = np.meshgrid(xs - cell["x"], ys - cell["y"])
    bearing, theta = geometry(dx, dy, ant.height_agl_m, a.rx_height)
    phi = (bearing - ant.azimuth_deg + 180.0) % 360.0 - 180.0
    g_overlay = ant.max_gain_dbi + pattern_db(ant, phi, theta)
    rt_iso, s_iso = rt_on_grid(a.rt_iso, gt, pl_iso.shape)
    rt_sec, s_sec = rt_on_grid(a.rt_sector, gt, pl_iso.shape)

    T = {"A_p1812_overlay": pl_iso - g_overlay, "B_p1812_inside": tl_ant,
         "C_rt_overlay": rt_iso - g_overlay, "D_rt_per_ray": rt_sec}
    d = np.hypot(dx, dy)
    beam = np.abs(phi) < 60
    both = np.isfinite(T["A_p1812_overlay"]) & np.isfinite(T["D_rt_per_ray"])
    diffs = {"D-C overlay error (RT)": ("D_rt_per_ray", "C_rt_overlay"),
             "B-A clearance angle vs overlay (P.1812)": ("B_p1812_inside", "A_p1812_overlay"),
             "C-A RT vs P.1812 propagation (same overlay)": ("C_rt_overlay", "A_p1812_overlay"),
             "D-A RT per ray vs current": ("D_rt_per_ray", "A_p1812_overlay"),
             "D-B RT per ray vs P.1812 inside": ("D_rt_per_ray", "B_p1812_inside")}
    bins = [(0, 300), (300, 1000), (1000, 2000), (2000, 3000), (3000, 5000)]
    res = {"cell": cell, "rt_settings": {"iso": {k: s_iso[k] for k in ("samples", "max_depth", "diffraction")},
                                          "sector": {k: s_sec[k] for k in ("samples", "max_depth", "diffraction")}},
           "levels_tl_db": {}, "differences_db": {}, "points": {}, "profile": []}
    for k, v in T.items():
        res["levels_tl_db"][k] = {f"{lo}-{hi} m": stats(v[both & beam & (d >= lo) & (d < hi)]) for lo, hi in bins}
    for name, (x, y) in diffs.items():
        dv = T[x] - T[y]
        res["differences_db"][name] = {
            "all": stats(dv[both]), "main_beam": stats(dv[both & beam]), "outside_beam": stats(dv[both & ~beam]),
            **{f"beam {lo}-{hi} m": stats(dv[both & beam & (d >= lo) & (d < hi)]) for lo, hi in bins}}
    rs = cell.get("rs_power_dbm")
    for spec in a.point:
        name, xy = spec.split("=")
        px, py = (float(v) for v in xy.split(","))
        c, r = int((px - gt[0]) / gt[1]), int((py - gt[3]) / gt[5])
        win = (slice(max(r - 2, 0), r + 3), slice(max(c - 2, 0), c + 3))   # 5x5 pixels (125 m) around the point
        def med(v):
            x = v[win][np.isfinite(v[win])]
            return round(float(np.median(x)), 1) if x.size else None
        res["points"][name] = {"distance_m": round(math.hypot(px - cell["x"], py - cell["y"])),
                               **{k: med(v) for k, v in T.items()}}
        if rs is not None:
            res["points"][name]["rsrp_dbm"] = {k: (round(rs - res["points"][name][k], 1) if res["points"][name][k] is not None else None)
                                               for k in T}
        # profile from the site to the point, every 100 m, 3x3-pixel medians
        L = math.hypot(px - cell["x"], py - cell["y"])
        for s in np.arange(100, L + 1, 100):
            qx, qy = cell["x"] + (px - cell["x"]) * s / L, cell["y"] + (py - cell["y"]) * s / L
            cc, rr = int((qx - gt[0]) / gt[1]), int((qy - gt[3]) / gt[5])
            wv = (slice(max(rr - 1, 0), rr + 2), slice(max(cc - 1, 0), cc + 2))
            row = {"to": name, "s_m": int(s)}
            for k, v in T.items():
                x = v[wv][np.isfinite(v[wv])]
                row[k] = round(float(np.median(x)), 1) if x.size else None
            res["profile"].append(row)
    pathlib.Path(a.out).write_text(json.dumps(res, indent=1))
    if a.tif_dir:
        od = pathlib.Path(a.tif_dir)
        od.mkdir(parents=True, exist_ok=True)
        src = gdal.Open(a.p1812_iso)
        for k, v in T.items():
            ds = gdal.GetDriverByName("GTiff").Create(str(od / f"{k}.tif"), w, h, 1, gdal.GDT_Float32, ["COMPRESS=DEFLATE"])
            ds.SetGeoTransform(gt)
            ds.SetProjection(src.GetProjection())
            ds.GetRasterBand(1).WriteArray(np.where(np.isfinite(v), v, NODATA).astype(np.float32))
            ds.GetRasterBand(1).SetNoDataValue(NODATA)
            ds = None
    print(json.dumps({"differences_db": {k: {kk: (vv or {}).get("median") for kk, vv in v.items()}
                                         for k, v in res["differences_db"].items()}, "points": res["points"]}, indent=1))


if __name__ == "__main__":
    main()
