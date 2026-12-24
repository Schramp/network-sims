"""Benchmark crc-covlib on one worker: one cell, 10 x 10 km grid at 25 m (400 x 400 = 160k points).

Measures single-process time per model and throughput with N parallel processes
(one Simulation per process, as crc-covlib requires). Synthetic transmitter, default Ypenburg (The Hague).
"""
import os, sys, time, json
from multiprocessing import Pool

sys.path.insert(0, os.environ.get("COVLIB_DIR", "/work/crc-covlib/python-wrapper"))
from crc_covlib import simulation as covlib

DEM_DIR = os.environ.get("DEM_DIR", "/work/dem")
import math
LAT = float(os.environ.get("SITE_LAT", "52.0454"))   # default: Ypenburg, The Hague
LON = float(os.environ.get("SITE_LON", "4.3584"))
HALF_DEG_LAT = 5000 / 111320                          # 5 km
HALF_DEG_LON = 5000 / (111320 * math.cos(math.radians(LAT)))
N = int(os.environ.get("GRID_N", "400"))   # 400 x 400 at 25 m


def load_custom_terrain(sim, path):
    """Pass a GeoTIFF to crc-covlib as in-memory terrain (WGS84 grid, rows south to north)."""
    import subprocess
    import numpy as np
    import rasterio
    wgs = path[:-4] + ".wgs84.vrt"
    if not os.path.exists(wgs):
        subprocess.run(["gdalwarp", "-q", "-of", "VRT", "-t_srs", "EPSG:4326", "-r", "bilinear", path, wgs], check=True)
    with rasterio.open(wgs) as ds:
        data = np.ascontiguousarray(np.flipud(ds.read(1, out_dtype="float32")))
        rx, ry = ds.res
        b = ds.bounds
        nodata = ds.nodata
        ok = sim.AddCustomTerrainElevData(b.bottom + ry / 2, b.left + rx / 2, b.top - ry / 2, b.right - rx / 2,
                                          ds.width, ds.height, data,
                                          nodata is not None, float(nodata) if nodata is not None else 0.0)
    if not ok:
        raise RuntimeError(f"AddCustomTerrainElevData failed for {path}")


def run(model_name, offset=0.0):
    sim = covlib.Simulation()
    sim.SetTransmitterLocation(LAT + offset, LON + offset)
    sim.SetTransmitterHeight(30)
    sim.SetTransmitterFrequency(1800)
    sim.SetReceiverHeightAboveGround(1.5)
    sim.SetPropagationModel(covlib.PropagationModel[model_name])
    load_s = 0.0
    if os.environ.get("TERRAIN_MODE") == "custom":
        # In-memory terrain without crc_covlib.helper (it imports modules that need ITU data files).
        t0 = time.perf_counter()
        for f in sorted(os.listdir(DEM_DIR)):
            if f.endswith(".tif"):
                load_custom_terrain(sim, os.path.join(DEM_DIR, f))
        sim.SetPrimaryTerrainElevDataSource(covlib.TerrainElevDataSource.TERR_ELEV_CUSTOM)
        load_s = time.perf_counter() - t0
    else:
        g = covlib.TerrainElevDataSource.TERR_ELEV_GEOTIFF
        sim.SetPrimaryTerrainElevDataSource(g)
        sim.SetTerrainElevDataSourceDirectory(g, DEM_DIR, useIndexFile=False)
    sim.SetTerrainElevDataSamplingResolution(float(os.environ.get("TERRAIN_RES", "25")))
    sim.SetReceptionAreaCorners(LAT - HALF_DEG_LAT, LON - HALF_DEG_LON, LAT + HALF_DEG_LAT, LON + HALF_DEG_LON)
    sim.SetReceptionAreaNumHorizontalPoints(N)
    sim.SetReceptionAreaNumVerticalPoints(N)
    sim.SetResultType(covlib.ResultType.PATH_LOSS_DB)
    t = time.perf_counter()
    sim.GenerateReceptionAreaResults()
    dt = time.perf_counter() - t
    return dict(model=model_name, seconds=round(dt, 2), load_seconds=round(load_s, 2), status=int(sim.GetGenerateStatus()),
                sample=round(sim.GetReceptionAreaResultValue(N // 4, N // 4), 1))


if __name__ == "__main__":
    models = sys.argv[1:] or ["FREE_SPACE", "EXTENDED_HATA", "LONGLEY_RICE"]
    procs = os.cpu_count()
    out = {"grid": f"{N}x{N}", "cpus": procs, "single": [], "parallel": []}
    for m in models:
        r = run(m); out["single"].append(r); print("single", r, flush=True)
    for m in (models if not os.environ.get("SKIP_PARALLEL") else []):
        t = time.perf_counter()
        with Pool(procs) as p:
            rs = p.starmap(run, [(m, 0.001 * i) for i in range(procs)])
        wall = time.perf_counter() - t
        r = dict(model=m, cells=procs, wall_seconds=round(wall, 2),
                 cells_per_hour=round(procs / wall * 3600))
        out["parallel"].append(r); print("parallel", r, flush=True)
    print(json.dumps(out))
