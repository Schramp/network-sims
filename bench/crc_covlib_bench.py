"""Benchmark crc-covlib on one worker: one cell, 10 x 10 km grid at 25 m (400 x 400 = 160k points).

Measures single-process time per model and throughput with N parallel processes
(one Simulation per process, as crc-covlib requires). Synthetic transmitter near Utrecht.
"""
import os, sys, time, json
from multiprocessing import Pool

sys.path.insert(0, os.environ.get("COVLIB_DIR", "/work/crc-covlib/python-wrapper"))
from crc_covlib import simulation as covlib

DEM_DIR = os.environ.get("DEM_DIR", "/work/dem")
LAT, LON = 52.0907, 5.1214                 # synthetic site
HALF_DEG_LAT = 5000 / 111320               # 5 km
HALF_DEG_LON = 5000 / (111320 * 0.6157)    # cos(52.09)
N = int(os.environ.get("GRID_N", "400"))   # 400 x 400 at 25 m


def run(model_name, offset=0.0):
    sim = covlib.Simulation()
    sim.SetTransmitterLocation(LAT + offset, LON + offset)
    sim.SetTransmitterHeight(30)
    sim.SetTransmitterFrequency(1800)
    sim.SetReceiverHeightAboveGround(1.5)
    sim.SetPropagationModel(covlib.PropagationModel[model_name])
    g = covlib.TerrainElevDataSource.TERR_ELEV_GEOTIFF
    sim.SetPrimaryTerrainElevDataSource(g)
    sim.SetTerrainElevDataSourceDirectory(g, DEM_DIR, useIndexFile=False)
    sim.SetTerrainElevDataSamplingResolution(25)
    sim.SetReceptionAreaCorners(LAT - HALF_DEG_LAT, LON - HALF_DEG_LON, LAT + HALF_DEG_LAT, LON + HALF_DEG_LON)
    sim.SetReceptionAreaNumHorizontalPoints(N)
    sim.SetReceptionAreaNumVerticalPoints(N)
    sim.SetResultType(covlib.ResultType.PATH_LOSS_DB)
    t = time.perf_counter()
    sim.GenerateReceptionAreaResults()
    dt = time.perf_counter() - t
    return dict(model=model_name, seconds=round(dt, 2), status=int(sim.GetGenerateStatus()),
                sample=round(sim.GetReceptionAreaResultValue(N // 4, N // 4), 1))


if __name__ == "__main__":
    models = sys.argv[1:] or ["FREE_SPACE", "EXTENDED_HATA", "LONGLEY_RICE"]
    procs = os.cpu_count()
    out = {"grid": f"{N}x{N}", "cpus": procs, "single": [], "parallel": []}
    for m in models:
        r = run(m); out["single"].append(r); print("single", r, flush=True)
    for m in models:
        t = time.perf_counter()
        with Pool(procs) as p:
            rs = p.starmap(run, [(m, 0.001 * i) for i in range(procs)])
        wall = time.perf_counter() - t
        r = dict(model=m, cells=procs, wall_seconds=round(wall, 2),
                 cells_per_hour=round(procs / wall * 3600))
        out["parallel"].append(r); print("parallel", r, flush=True)
    print(json.dumps(out))
