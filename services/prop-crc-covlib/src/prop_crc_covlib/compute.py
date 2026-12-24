"""Run one propagation.v1 job with crc-covlib and put the result on the requested grid.

crc-covlib computes a regular lat/lon reception area. We compute that area over
the WGS84 envelope of the requested window, at about the grid's pixel size, then
warp it onto the exact window of the GridSpec (projected CRS). Pixels further than
``max_range_m`` from the site are nodata (not computed), as the contract requires.
Runs in a worker process: one crc-covlib Simulation per process.
"""

from __future__ import annotations

import json
import math
from pathlib import Path

import numpy as np
from osgeo import gdal, osr

from ns_contracts import GridTarget, PropagationInputs

gdal.UseExceptions()

NODATA = -9999.0
MODELS = ("FREE_SPACE", "EXTENDED_HATA", "LONGLEY_RICE", "CRC_MLPL")
MAX_AREA_POINTS = 25_000_000  # guard against accidental huge jobs


def _srs(code: str) -> osr.SpatialReference:
    s = osr.SpatialReference()
    s.SetFromUserInput(code)
    s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return s


def window_bounds(t: GridTarget) -> tuple[float, float, float, float]:
    g, w, p = t.grid, t.window, t.grid.pixel_size_m
    x0 = g.x_min + w.col_off * p
    y1 = g.y_max - w.row_off * p
    return x0, y1 - w.height * p, x0 + w.width * p, y1


def _to_wgs84_envelope(crs: str, b: tuple[float, float, float, float], n: int = 21):
    ct = osr.CoordinateTransformation(_srs(crs), _srs("EPSG:4326"))
    x0, y0, x1, y1 = b
    pts = []
    for k in range(n):
        f = k / (n - 1)
        pts += [(x0 + f * (x1 - x0), y0), (x0 + f * (x1 - x0), y1), (x0, y0 + f * (y1 - y0)), (x1, y0 + f * (y1 - y0))]
    ll = [ct.TransformPoint(x, y)[:2] for x, y in pts]
    return min(p[0] for p in ll), min(p[1] for p in ll), max(p[0] for p in ll), max(p[1] for p in ll)


def load_terrain(sim, path: str, meta: dict) -> None:
    """Pass a WGS84 npy terrain view to crc-covlib (rows south → north, corners at pixel centres)."""
    from crc_covlib import simulation as covlib

    g = meta["grid"]
    if g["crs"] != "EPSG:4326":
        raise ValueError("crc-covlib adapter needs a terrain view in EPSG:4326")
    gt, w, h = g["geotransform"], g["width"], g["height"]
    z = np.ascontiguousarray(np.flipud(np.load(path).astype(np.float32)))
    lon0, lat1 = gt[0] + gt[1] / 2, gt[3] + gt[5] / 2
    lon1, lat0 = gt[0] + gt[1] * (w - 0.5), gt[3] + gt[5] * (h - 0.5)
    if not sim.AddCustomTerrainElevData(lat0, lon0, lat1, lon1, w, h, z, True, float(g["nodata"])):
        raise RuntimeError("AddCustomTerrainElevData failed")
    sim.SetPrimaryTerrainElevDataSource(covlib.TerrainElevDataSource.TERR_ELEV_CUSTOM)


def run(inputs_json: dict, views: dict, options: dict, out_dir: str) -> dict:
    """Compute and write ``path_loss.tif`` (COG, Float32) in out_dir. Returns a summary."""
    from crc_covlib import simulation as covlib

    inputs = PropagationInputs.model_validate(inputs_json)
    if not isinstance(inputs.target, GridTarget):
        raise NotImplementedError("points mode not implemented yet")
    model = options.get("model", "LONGLEY_RICE")
    if model not in MODELS:
        raise ValueError(f"model {model!r} not supported; choose from {MODELS}")
    t, src = inputs.target, inputs.source
    crs, p = t.grid.crs, t.grid.pixel_size_m

    # 1. reception area in lat/lon covering the window, at about the grid resolution
    b = window_bounds(t)
    lon0, lat0, lon1, lat1 = _to_wgs84_envelope(crs, b)
    lat_c = math.radians((lat0 + lat1) / 2)
    dlat, dlon = p / 111_320.0, p / (111_320.0 * math.cos(lat_c))
    lon0, lat0, lon1, lat1 = lon0 - dlon, lat0 - dlat, lon1 + dlon, lat1 + dlat
    nx, ny = math.ceil((lon1 - lon0) / dlon) + 1, math.ceil((lat1 - lat0) / dlat) + 1
    if nx * ny > MAX_AREA_POINTS:
        raise ValueError(f"reception area too large ({nx} x {ny})")

    sim = covlib.Simulation()
    sim.SetTransmitterLocation(src.position.lat, src.position.lon)
    sim.SetTransmitterHeight(src.height_agl_m)
    sim.SetTransmitterFrequency(src.frequency_mhz)
    sim.SetReceiverHeightAboveGround(inputs.receiver.height_agl_m)
    sim.SetPropagationModel(covlib.PropagationModel[model])
    if model != "FREE_SPACE":
        ref = inputs.geodata.terrain
        v = views[ref.view_id]
        load_terrain(sim, v["path"], v["meta"])
        sim.SetTerrainElevDataSamplingResolution(float(options.get("terrain_sampling_m", max(p, 5.0))))
    sim.SetReceptionAreaCorners(lat0, lon0, lat1, lon1)
    sim.SetReceptionAreaNumHorizontalPoints(nx)
    sim.SetReceptionAreaNumVerticalPoints(ny)
    sim.SetResultType(covlib.ResultType.PATH_LOSS_DB)
    sim.GenerateReceptionAreaResults()
    status = int(sim.GetGenerateStatus())

    # 2. read results; index (0, 0) is the south-west corner
    get = sim.GetReceptionAreaResultValue
    area = np.empty((ny, nx), dtype=np.float32)
    for y in range(ny):
        area[ny - 1 - y, :] = [get(x, y) for x in range(nx)]

    # 3. warp the lat/lon area onto the exact grid window
    sx, sy = (lon1 - lon0) / (nx - 1), (lat1 - lat0) / (ny - 1)
    mem = gdal.GetDriverByName("MEM").Create("", nx, ny, 1, gdal.GDT_Float32)
    mem.SetGeoTransform((lon0 - sx / 2, sx, 0, lat1 + sy / 2, 0, -sy))
    mem.SetProjection(_srs("EPSG:4326").ExportToWkt())
    mem.GetRasterBand(1).WriteArray(area)
    mem.GetRasterBand(1).SetNoDataValue(NODATA)
    out = gdal.Warp("", mem, format="MEM", dstSRS=crs, outputBounds=b, xRes=p, yRes=p,
                    resampleAlg="bilinear", srcNodata=NODATA, dstNodata=NODATA, outputType=gdal.GDT_Float32)
    pl = out.GetRasterBand(1).ReadAsArray()

    # 4. nodata beyond max_range_m (distance in the projected grid CRS)
    ct = osr.CoordinateTransformation(_srs("EPSG:4326"), _srs(crs))
    sx_m, sy_m = ct.TransformPoint(src.position.lon, src.position.lat)[:2]
    xs = b[0] + (np.arange(t.window.width) + 0.5) * p
    ys = b[3] - (np.arange(t.window.height) + 0.5) * p
    d = np.hypot(xs[None, :] - sx_m, ys[:, None] - sy_m)
    pl[d > inputs.max_range_m] = NODATA
    out.GetRasterBand(1).WriteArray(pl)
    out.GetRasterBand(1).SetNoDataValue(NODATA)
    out.GetRasterBand(1).SetDescription("path_loss_db")

    od = Path(out_dir)
    od.mkdir(parents=True, exist_ok=True)
    path = od / "path_loss.tif"
    gdal.Translate(str(path), out, format="COG",
                   creationOptions=["COMPRESS=DEFLATE", "PREDICTOR=YES", "BLOCKSIZE=512", "OVERVIEWS=NONE"])
    valid = pl[pl != NODATA]
    summary = {
        "model": model, "generate_status": status, "area_points": [nx, ny],
        "window": [t.window.width, t.window.height],
        "path_loss_db": {"min": float(valid.min()), "max": float(valid.max())} if valid.size else None,
    }
    (od / "summary.json").write_text(json.dumps(summary, indent=2))
    return {"path": str(path), "summary": summary}
