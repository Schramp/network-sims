"""Sionna RT radio map for one cell in a scene from build_scene.py.

Two antenna modes, so per-ray pattern application can be compared with the geometric overlay:

- ``iso``: isotropic transmitter; the result is path loss (pattern applied afterwards as an overlay).
- ``sector``: the TR 36.814 sector pattern of the cell (same formula as libs/linkbudget), with the
  down-tilt inside the pattern (electrical tilt: the same at every azimuth), applied per ray at its
  departure direction; the result is transmission loss (path loss minus TX gain).

    python radiomap.py --scene scene_dir --cell cell.json --antenna sector --out out.npz [--variant cuda_ad_mono_polarized]

cell.json: {"x": .., "y": .. (scene CRS, m), "height_agl_m": .., "frequency_mhz": .., "azimuth_deg": ..,
"tilt_deg": .., "max_gain_dbi": .., "pattern": {"phi3db_deg", "theta3db_deg", "a_max_db", "sla_v_db"}}
Output npz: loss_db [ny, nx] (row 0 = north), x0/y1 of the map's outer corner in the scene CRS, cell size,
and the settings; nan where no ray arrived.
"""
from __future__ import annotations

import argparse
import json
import math
import pathlib
import time

import numpy as np


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--scene", required=True)
    ap.add_argument("--cell", required=True)
    ap.add_argument("--antenna", choices=["iso", "sector"], required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--variant", default="cuda_ad_mono_polarized")
    ap.add_argument("--cell-size", type=float, default=10.0)
    ap.add_argument("--rx-height", type=float, default=1.5)
    ap.add_argument("--window", help="x0,y0,x1,y1 in the scene CRS (default: whole scene)")
    ap.add_argument("--samples", type=float, default=1e7, help="rays per transmitter")
    ap.add_argument("--max-depth", type=int, default=5)
    ap.add_argument("--no-diffraction", action="store_true")
    ap.add_argument("--refraction", action="store_true", help="transmission through walls (indoor cells)")
    ap.add_argument("--diffuse", action="store_true", help="diffuse reflection")
    a = ap.parse_args()

    import mitsuba as mi
    mi.set_variant(a.variant)
    import drjit as dr
    import sionna.rt as rt
    from sionna.rt.antenna_pattern import PolarizedAntennaPattern, register_antenna_pattern

    scene_dir = pathlib.Path(a.scene)
    meta = json.loads((scene_dir / "scene.json").read_text())
    ox, oy = meta["origin"]
    cell = json.loads(pathlib.Path(a.cell).read_text())
    p = cell["pattern"]
    phi3, th3 = math.radians(p["phi3db_deg"]), math.radians(p["theta3db_deg"])
    a_max, sla, g_max, tilt = float(p["a_max_db"]), float(p["sla_v_db"]), float(cell["max_gain_dbi"]), math.radians(cell["tilt_deg"])

    def v_sector(theta, phi):
        # theta: zenith angle; theta - pi/2 is the angle below the horizon (positive down), as in the overlay
        phi = phi + dr.pi
        phi -= dr.floor(phi / (2.0 * dr.pi)) * 2.0 * dr.pi
        phi -= dr.pi
        a_v = -dr.minimum(12.0 * ((theta - dr.pi / 2.0 - tilt) / th3) ** 2, sla)
        a_h = -dr.minimum(12.0 * (phi / phi3) ** 2, a_max)
        g_db = -dr.minimum(-(a_v + a_h), a_max) + g_max
        return mi.Complex2f(dr.sqrt(dr.power(10.0, g_db / 10.0)), 0)

    register_antenna_pattern("ns_sector", lambda *, polarization, polarization_model="tr38901_2":
                             PolarizedAntennaPattern(v_pattern=v_sector, polarization=polarization,
                                                     polarization_model=polarization_model))

    t0 = time.time()
    scene = rt.load_scene(str(scene_dir / "scene.xml"))
    t_load = time.time() - t0
    scene.frequency = float(cell["frequency_mhz"]) * 1e6
    scene.tx_array = rt.PlanarArray(num_rows=1, num_cols=1, pattern="ns_sector" if a.antenna == "sector" else "iso",
                                    polarization="V")
    scene.rx_array = rt.PlanarArray(num_rows=1, num_cols=1, pattern="iso", polarization="V")
    # Sionna yaw is counter-clockwise from +x (east); compass azimuth is clockwise from north
    yaw = math.radians(90.0 - float(cell["azimuth_deg"])) if a.antenna == "sector" else 0.0
    scene.add(rt.Transmitter(name="tx", position=mi.Point3f(cell["x"] - ox, cell["y"] - oy, float(cell["height_agl_m"])),
                             orientation=mi.Point3f(yaw, 0.0, 0.0), power_dbm=0.0))

    w = [float(v) for v in a.window.split(",")] if a.window else meta["window"]
    cs = a.cell_size
    nx, ny = int(round((w[2] - w[0]) / cs)), int(round((w[3] - w[1]) / cs))
    cx, cy = (w[0] + nx * cs / 2) - ox, (w[1] + ny * cs / 2) - oy
    solver = rt.RadioMapSolver()
    diff = not a.no_diffraction
    t1 = time.time()
    rm = solver(scene, center=mi.Point3f(cx, cy, a.rx_height), orientation=mi.Point3f(0, 0, 0),
                size=mi.Point2f(nx * cs, ny * cs), cell_size=mi.Point2f(cs, cs), samples_per_tx=int(a.samples),
                max_depth=a.max_depth, los=True, specular_reflection=True, diffuse_reflection=a.diffuse,
                refraction=a.refraction, diffraction=diff, edge_diffraction=diff)
    pg = np.array(rm.path_gain.numpy())[0]          # [ny, nx], row 0 at the lowest y
    t_solve = time.time() - t1
    with np.errstate(divide="ignore"):
        loss = np.where(pg > 0, -10.0 * np.log10(pg), np.nan)
    loss = np.flipud(loss).astype(np.float32)       # row 0 = north
    settings = {"antenna": a.antenna, "variant": a.variant, "samples": int(a.samples), "max_depth": a.max_depth,
                "diffraction": diff, "refraction": a.refraction, "diffuse": a.diffuse, "rx_height": a.rx_height,
                "frequency_mhz": cell["frequency_mhz"], "seconds_load": round(t_load, 1), "seconds_solve": round(t_solve, 1),
                "scene": meta, "cell": cell,
                "quantity": "transmission_loss_db" if a.antenna == "sector" else "path_loss_db"}
    np.savez_compressed(a.out, loss_db=loss, x0=w[0], y1=w[1] + ny * cs, cell_size=cs, settings=json.dumps(settings))
    print(json.dumps({k: settings[k] for k in ("antenna", "seconds_load", "seconds_solve", "samples", "max_depth", "diffraction")},
                     ), "valid cells:", int(np.isfinite(loss).sum()), "of", loss.size)


if __name__ == "__main__":
    main()
