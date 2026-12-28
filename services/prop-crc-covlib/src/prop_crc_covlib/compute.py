"""Run one propagation.v1 job with crc-covlib and put the result on the requested grid.

crc-covlib computes a regular lat/lon reception area. We compute that area over
the WGS84 envelope of the requested window, at about the grid's pixel size, then
warp it onto the exact window of the GridSpec (projected CRS). Pixels further than
``max_range_m`` from the site are nodata (not computed), as the contract requires.
Runs in a worker process: one crc-covlib Simulation per process.
"""

from __future__ import annotations

import csv
import json
import math
from pathlib import Path

import numpy as np
from osgeo import gdal, osr

from ns_contracts import GridTarget, PointsTarget, PropagationInputs

gdal.UseExceptions()

NODATA = -9999.0
MODELS = ("FREE_SPACE", "EXTENDED_HATA", "LONGLEY_RICE", "CRC_MLPL", "ITU_R_P_1812")
SURFACE_MODELS = ("ITU_R_P_1812",)  # models that read the surface (DSM) view for profile obstacles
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


def load_terrain(sim, path: str, meta: dict, surface: bool = False) -> None:
    """Pass a WGS84 npy view to crc-covlib as terrain (DTM) or surface (DSM) elevation data
    (rows south → north, corners at pixel centres)."""
    from crc_covlib import simulation as covlib

    g = meta["grid"]
    if g["crs"] != "EPSG:4326":
        raise ValueError("crc-covlib adapter needs elevation views in EPSG:4326")
    gt, w, h = g["geotransform"], g["width"], g["height"]
    z = np.ascontiguousarray(np.flipud(np.load(path).astype(np.float32)))
    lon0, lat1 = gt[0] + gt[1] / 2, gt[3] + gt[5] / 2
    lon1, lat0 = gt[0] + gt[1] * (w - 0.5), gt[3] + gt[5] * (h - 0.5)
    if surface:
        if not sim.AddCustomSurfaceElevData(lat0, lon0, lat1, lon1, w, h, z, True, float(g["nodata"])):
            raise RuntimeError("AddCustomSurfaceElevData failed")
        sim.SetPrimarySurfaceElevDataSource(covlib.SurfaceElevDataSource.SURF_ELEV_CUSTOM)
        return
    if not sim.AddCustomTerrainElevData(lat0, lon0, lat1, lon1, w, h, z, True, float(g["nodata"])):
        raise RuntimeError("AddCustomTerrainElevData failed")
    sim.SetPrimaryTerrainElevDataSource(covlib.TerrainElevDataSource.TERR_ELEV_CUSTOM)


def _simulation(inputs: PropagationInputs, views: dict, options: dict, pixel_m: float):
    """crc-covlib Simulation set up for the source, model and terrain of a job."""
    from crc_covlib import simulation as covlib

    model = options.get("model", "LONGLEY_RICE")
    if model not in MODELS:
        raise ValueError(f"model {model!r} not supported; choose from {MODELS}")
    src = inputs.source
    sim = covlib.Simulation()
    sim.SetTransmitterLocation(src.position.lat, src.position.lon)
    sim.SetTransmitterHeight(src.height_agl_m)
    sim.SetTransmitterFrequency(src.frequency_mhz)
    sim.SetReceiverHeightAboveGround(inputs.receiver.height_agl_m)
    sim.SetPropagationModel(covlib.PropagationModel[model])
    if model != "FREE_SPACE":
        v = views[inputs.geodata.terrain.view_id]
        load_terrain(sim, v["path"], v["meta"])
        sim.SetTerrainElevDataSamplingResolution(float(options.get("terrain_sampling_m", max(pixel_m, 5.0))))
    if model in SURFACE_MODELS:
        # Terrain (DTM) gives ground level at both ends; the surface (DSM) adds buildings and trees to the
        # path profile, so obstacles shadow while the receiver stays at street level.
        ref = inputs.geodata.surface
        if ref is None or ref.view_id not in views:
            raise ValueError(f"{model} needs a surface (DSM) view")
        v = views[ref.view_id]
        load_terrain(sim, v["path"], v["meta"], surface=True)
        sim.SetITURP1812SurfaceProfileMethod(covlib.P1812SurfaceProfileMethod.P1812_USE_SURFACE_ELEV_DATA)
        sim.SetITURP1812TimePercentage(float(options.get("time_percent", 50.0)))
        sim.SetITURP1812LocationPercentage(float(options.get("location_percent", 50.0)))
    if options.get("tx_antenna"):
        set_tx_antenna(sim, options["tx_antenna"])
    sim.SetResultType(result_type(options))
    return sim, model


def antenna_pattern_tables(a: dict) -> tuple[list[tuple[float, float]], list[tuple[float, float]]]:
    """Horizontal (azimuth relative to boresight, gain dB) and vertical (elevation angle, +90 = nadir, gain dB)
    tables of the 3GPP TR 36.814 sector pattern, normalised to 0 dB at boresight, untilted."""
    phi3, th3 = float(a["phi3db_deg"]), float(a["theta3db_deg"])
    a_max, sla = float(a.get("a_max_db", 25.0)), float(a.get("sla_v_db", 20.0))
    h = [(az, -min(12.0 * (((az + 180.0) % 360.0 - 180.0) / phi3) ** 2, a_max)) for az in np.arange(0.0, 360.0, 1.0)]
    v = [(el, -min(12.0 * (el / th3) ** 2, sla)) for el in np.arange(-90.0, 90.001, 0.25)]
    return h, v


def set_tx_antenna(sim, a: dict) -> None:
    """Pattern inside crc-covlib (experimental option ``tx_antenna``): with TRANSMISSION_LOSS_DB the result
    includes the transmitter gain. crc-covlib takes the vertical gain at the direct angle in line of sight and
    at the terrain clearance angle (radio horizon) otherwise, unlike a geometric overlay."""
    from crc_covlib import simulation as covlib

    tx = covlib.Terminal.TRANSMITTER
    h, v = antenna_pattern_tables(a)
    sim.ClearAntennaPatterns(tx)
    for az, g in h:
        sim.AddAntennaHorizontalPatternEntry(tx, float(az), float(g))
    for el, g in v:
        sim.AddAntennaVerticalPatternEntry(tx, 0, float(el), float(g))
    sim.SetAntennaMaximumGain(tx, float(a.get("max_gain_dbi", 17.0)))
    sim.SetAntennaBearing(tx, covlib.BearingReference.TRUE_NORTH, float(a["azimuth_deg"]) % 360.0)
    sim.SetAntennaElectricalTilt(tx, float(a.get("tilt_deg", 0.0)))
    sim.SetAntennaPatternApproximationMethod(tx, covlib.PatternApproximationMethod[a.get("approximation", "SUMMING")])


def result_type(options: dict):
    from crc_covlib import simulation as covlib

    return covlib.ResultType.TRANSMISSION_LOSS_DB if options.get("tx_antenna") else covlib.ResultType.PATH_LOSS_DB


def haversine_m(lon1, lat1, lon2, lat2):
    r = 6_371_008.8
    p1, p2 = np.radians(lat1), np.radians(lat2)
    a = np.sin((p2 - p1) / 2) ** 2 + np.cos(p1) * np.cos(p2) * np.sin(np.radians(lon2 - lon1) / 2) ** 2
    return 2 * r * np.arcsin(np.sqrt(a))


def run_points(inputs: PropagationInputs, resolved: dict, options: dict, out_dir: str) -> dict:
    """Points mode: path loss at each (id, lon, lat) of the table; nodata beyond max_range_m."""
    t = inputs.target
    assert isinstance(t, PointsTarget)
    table = resolved.get("artefacts", {}).get(t.points.id)
    if table is None:
        raise ValueError("points table not resolved to a local path (runner adds inputs._resolved.artefacts)")
    with open(table["path"], newline="") as fh:
        rows = list(csv.DictReader(fh))
    if not rows or not {"id", "lon", "lat"} <= set(rows[0]):
        raise ValueError("points table needs columns id,lon,lat")
    sim, model = _simulation(inputs, resolved.get("views", {}), options, pixel_m=float(options.get("terrain_sampling_m", 10)))
    src = inputs.source.position
    od = Path(out_dir)
    od.mkdir(parents=True, exist_ok=True)
    path = od / "path_loss_points.csv"
    n_valid = 0
    with open(path, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["id", "path_loss_db"])
        for r in rows:
            lon, lat = float(r["lon"]), float(r["lat"])
            if haversine_m(src.lon, src.lat, lon, lat) > inputs.max_range_m:
                w.writerow([r["id"], NODATA])
                continue
            w.writerow([r["id"], round(float(sim.GenerateReceptionPointResult(lat, lon)), 3)])
            n_valid += 1
    summary = {"model": model, "points": len(rows), "computed": n_valid}
    (od / "summary.json").write_text(json.dumps(summary, indent=2))
    return {"path": str(path), "summary": summary, "media_type": "text/csv", "kind": "table"}


def run(inputs_json: dict, resolved: dict, options: dict, out_dir: str) -> dict:
    """Compute one job; grid mode writes ``path_loss.tif`` (COG), points mode ``path_loss_points.csv``."""
    from crc_covlib import simulation as covlib

    inputs = PropagationInputs.model_validate(inputs_json)
    if isinstance(inputs.target, PointsTarget):
        return run_points(inputs, resolved, options, out_dir)
    views = resolved.get("views", {})
    t, src = inputs.target, inputs.source
    crs, p = t.grid.crs, t.grid.pixel_size_m
    sim, model = _simulation(inputs, views, options, pixel_m=p)

    # 1. reception area in lat/lon covering the window, at about the grid resolution
    b = window_bounds(t)
    lon0, lat0, lon1, lat1 = _to_wgs84_envelope(crs, b)
    lat_c = math.radians((lat0 + lat1) / 2)
    dlat, dlon = p / 111_320.0, p / (111_320.0 * math.cos(lat_c))
    lon0, lat0, lon1, lat1 = lon0 - dlon, lat0 - dlat, lon1 + dlon, lat1 + dlat
    nx, ny = math.ceil((lon1 - lon0) / dlon) + 1, math.ceil((lat1 - lat0) / dlat) + 1
    if nx * ny > MAX_AREA_POINTS:
        raise ValueError(f"reception area too large ({nx} x {ny})")

    sim.SetReceptionAreaCorners(lat0, lon0, lat1, lon1)
    sim.SetReceptionAreaNumHorizontalPoints(nx)
    sim.SetReceptionAreaNumVerticalPoints(ny)
    sim.SetResultType(result_type(options))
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
    quantity = "transmission_loss_db" if options.get("tx_antenna") else "path_loss_db"
    out.GetRasterBand(1).SetDescription(quantity)

    od = Path(out_dir)
    od.mkdir(parents=True, exist_ok=True)
    path = od / "path_loss.tif"
    gdal.Translate(str(path), out, format="COG",
                   creationOptions=["COMPRESS=DEFLATE", "PREDICTOR=YES", "BLOCKSIZE=512", "OVERVIEWS=NONE"])
    valid = pl[pl != NODATA]
    summary = {
        "model": model, "quantity": quantity, "generate_status": status, "area_points": [nx, ny],
        "window": [t.window.width, t.window.height],
        "path_loss_db": {"min": float(valid.min()), "max": float(valid.max())} if valid.size else None,
    }
    (od / "summary.json").write_text(json.dumps(summary, indent=2))
    return {"path": str(path), "summary": summary, "media_type": "image/tiff; application=geotiff; profile=cloud-optimized",
            "kind": "raster"}
