"""Contract tests for the crc-covlib adapter on synthetic terrain (docs/contracts.md section 8)."""

import json
import math

import numpy as np
import pytest
from osgeo import gdal

from ns_contracts import (
    Extent, GeodataInputs, GridSpec, GridTarget, Layer, Position, PropagationInputs, RadioSource,
    TargetGrid, TerrainDataset, TerrainInput, TerrainViewRef, ViewFormat,
)
from prop_crc_covlib.compute import NODATA, run

CRS = "EPSG:32631"
SITE = Position(lon=3.0, lat=52.0)  # on the UTM 31 central meridian: x = 500000


def _project(pos):
    from osgeo import osr
    a, b = osr.SpatialReference(), osr.SpatialReference()
    a.ImportFromEPSG(4326)
    b.ImportFromEPSG(32631)
    for s in (a, b):
        s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return osr.CoordinateTransformation(a, b).TransformPoint(pos.lon, pos.lat)[:2]


SITE_X, SITE_Y = _project(SITE)
DATASET = TerrainDataset(id="synthetic-dtm", layer="dtm", crs=CRS, crs_kind="projected", vertical_datum="EPSG:5773",
                         resolution=5, unit="m", coverage={"lon_min": 2, "lat_min": 51, "lon_max": 4, "lat_max": 53},
                         licence="synthetic")


def view(tmp_path, ridge_m: float = 0.0):
    """Synthetic WGS84 npy terrain view: flat at 0 m, optional north-south ridge 2 km east of the site."""
    res = 0.00005
    lon0, lat1, w, h = 2.85, 52.10, 6000, 4000
    lons = lon0 + (np.arange(w) + 0.5) * res
    z = np.zeros((h, w), dtype=np.float32)
    if ridge_m:
        ridge_lon = 3.0 + 2000 / (111_320 * math.cos(math.radians(52)))
        z[:, np.abs(lons - ridge_lon) < 0.0003] = ridge_m
    path = tmp_path / f"view_{int(ridge_m)}.npy"
    np.save(path, z)
    meta = {"grid": {"crs": "EPSG:4326", "geotransform": [lon0, res, 0, lat1, 0, -res], "width": w, "height": h,
                     "nodata": NODATA}}
    recipe = TerrainInput(layer=Layer.dtm, format=ViewFormat.npy,
                          target=TargetGrid(crs="EPSG:4326", resolution=res, unit="deg")).recipe_for(
        DATASET, Extent.around(CRS, SITE_X, SITE_Y, 6_000))
    ref = TerrainViewRef.for_recipe(recipe)
    return ref, {"views": {ref.view_id: {"path": str(path), "meta": meta}}}


def inputs(ref, max_range=4_000.0, pixel=50.0):
    grid = GridSpec.covering(CRS, SITE_X - 5_000, SITE_Y - 5_000, SITE_X + 5_000, SITE_Y + 5_000, pixel)
    return PropagationInputs(
        source=RadioSource(site_id="s", position=SITE, height_agl_m=30, frequency_mhz=1800),
        target=GridTarget(grid=grid, window=grid.window_around(SITE_X, SITE_Y, max_range)),
        geodata=GeodataInputs(terrain=ref), max_range_m=max_range,
    )


def read(path):
    ds = gdal.Open(path)
    return ds, ds.GetRasterBand(1).ReadAsArray()


def fspl(d_m, f_mhz):
    return 20 * math.log10(d_m / 1000) + 20 * math.log10(f_mhz) + 32.45


def test_free_space_matches_formula_and_grid(tmp_path):
    ref, views = view(tmp_path)
    inp = inputs(ref)
    r = run(inp.model_dump(mode="json"), views, {"model": "FREE_SPACE"}, str(tmp_path / "out"))
    ds, z = read(r["path"])
    t = inp.target
    gt = ds.GetGeoTransform()
    assert (ds.RasterXSize, ds.RasterYSize) == (t.window.width, t.window.height)
    assert gt[0] == t.grid.x_min + t.window.col_off * 50 and gt[1] == 50
    # pixel 3 km north of the site
    col = int((SITE_X - gt[0]) / 50)
    row = int((gt[3] - (SITE_Y + 3_000)) / 50)
    d = math.hypot(3_000, 28.5)
    assert z[row, col] == pytest.approx(fspl(d, 1800), abs=1.0)


def test_tx_antenna_gives_transmission_loss_with_pattern(tmp_path):
    """Pattern inside crc-covlib: boresight north, 6 deg down-tilt. North: FSPL - Gmax - vertical loss at the
    direct elevation angle; south: the horizontal back-lobe floor a_max on top."""
    ref, views = view(tmp_path)
    inp = inputs(ref)
    ant = {"azimuth_deg": 0, "tilt_deg": 6.0, "max_gain_dbi": 17.0, "phi3db_deg": 65, "theta3db_deg": 7.0,
           "a_max_db": 25.0, "sla_v_db": 20.0, "approximation": "SUMMING"}
    r = run(inp.model_dump(mode="json"), views, {"model": "FREE_SPACE", "tx_antenna": ant}, str(tmp_path / "a"))
    assert r["summary"]["quantity"] == "transmission_loss_db"
    ds, z = read(r["path"])
    gt = ds.GetGeoTransform()
    col = int((SITE_X - gt[0]) / 50)
    north = int((gt[3] - (SITE_Y + 3_000)) / 50)
    south = int((gt[3] - (SITE_Y - 3_000)) / 50)
    d = math.hypot(3_000, 28.5)
    elev = math.degrees(math.atan(28.5 / 3_000))
    a_v = min(12 * ((elev - 6.0) / 7.0) ** 2, 20.0)
    assert z[north, col] == pytest.approx(fspl(d, 1800) - 17.0 + a_v, abs=1.0)
    assert z[south, col] == pytest.approx(fspl(d, 1800) - 17.0 + a_v + 25.0, abs=1.5)


def test_nodata_beyond_max_range(tmp_path):
    ref, views = view(tmp_path)
    r = run(inputs(ref, max_range=2_000).model_dump(mode="json"), views, {"model": "FREE_SPACE"}, str(tmp_path / "o"))
    _, z = read(r["path"])
    assert z[0, 0] == NODATA and z[z.shape[0] // 2, z.shape[1] // 2] != NODATA


def test_longley_rice_at_least_free_space_and_ridge_shadows(tmp_path):
    flat_ref, flat_views = view(tmp_path)
    ridge_ref, ridge_views = view(tmp_path, ridge_m=60)
    opts = {"model": "LONGLEY_RICE", "terrain_sampling_m": 10}
    fs = run(inputs(flat_ref).model_dump(mode="json"), flat_views, {"model": "FREE_SPACE"}, str(tmp_path / "fs"))
    flat = run(inputs(flat_ref).model_dump(mode="json"), flat_views, opts, str(tmp_path / "flat"))
    ridge = run(inputs(ridge_ref).model_dump(mode="json"), ridge_views, opts, str(tmp_path / "ridge"))
    _, zfs = read(fs["path"])
    _, zf = read(flat["path"])
    ds, zr = read(ridge["path"])
    ok = (zf != NODATA) & (zfs != NODATA)
    # Two-ray ground reflection: constructive interference can give at most 6 dB less loss than free space.
    diff = zf[ok] - zfs[ok]
    assert diff.min() >= -6.1 and np.median(diff) >= 0
    gt = ds.GetGeoTransform()
    row = int((gt[3] - SITE_Y) / 50)
    east = int((SITE_X + 3_500 - gt[0]) / 50)   # behind the ridge
    west = int((SITE_X - 3_500 - gt[0]) / 50)   # same distance, no ridge
    assert zr[row, east] > zr[row, west] + 6.0
    assert json.load(open(tmp_path / "ridge" / "summary.json"))["model"] == "LONGLEY_RICE"


def test_points_mode_matches_grid(tmp_path):
    """Path loss at points equals the grid result at the same places (bilinear warp tolerance)."""
    from ns_contracts import ArtefactRef, PointsTarget
    from osgeo import osr

    ridge_ref, resolved = view(tmp_path, ridge_m=60)
    opts = {"model": "LONGLEY_RICE", "terrain_sampling_m": 10}
    grid_inp = inputs(ridge_ref)
    g = run(grid_inp.model_dump(mode="json"), resolved, opts, str(tmp_path / "grid"))
    ds, z = read(g["path"])
    gt = ds.GetGeoTransform()
    a, b = osr.SpatialReference(), osr.SpatialReference()
    a.ImportFromEPSG(32631); b.ImportFromEPSG(4326)
    for s_ in (a, b):
        s_.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    to_ll = osr.CoordinateTransformation(a, b)
    pts, expect = [], {}
    for i, (dx, dy) in enumerate([(3_500, 0), (-3_500, 0), (0, 2_000), (1_200, -2_500), (9_000, 0)]):
        x, y = SITE_X + dx, SITE_Y + dy
        lon, lat = to_ll.TransformPoint(x, y)[:2]
        pts.append(f"p{i},{lon:.7f},{lat:.7f}")
        col, row = int((x - gt[0]) / gt[1]), int((gt[3] - y) / -gt[5])
        if 0 <= row < z.shape[0] and 0 <= col < z.shape[1]:
            expect[f"p{i}"] = z[row, col]
    table = tmp_path / "points.csv"
    table.write_text("id,lon,lat\n" + "\n".join(pts) + "\n")
    ref = ArtefactRef(id="sha256:" + "d" * 64, uri=table.as_uri(), media_type="text/csv", kind="table")
    pinp = grid_inp.model_copy(update={"target": PointsTarget(points=ref)})
    resolved = {**resolved, "artefacts": {ref.id: {"path": str(table)}}}
    r = run(pinp.model_dump(mode="json"), resolved, opts, str(tmp_path / "pts"))
    import csv as _csv
    got = {row["id"]: float(row["path_loss_db"]) for row in _csv.DictReader(open(r["path"]))}
    assert got["p4"] == NODATA  # 9 km > max_range 4 km
    for k in ("p0", "p1", "p2", "p3"):
        assert got[k] == pytest.approx(float(expect[k]), abs=3.0), k
    assert got["p0"] > got["p1"] + 6.0  # behind the ridge


def surface_view(tmp_path, wall_m: float):
    """DSM-layer view: flat, optional 'building wall' 2 km east of the site (only in the surface)."""
    d = tmp_path / "dsm"
    d.mkdir()
    _, resolved = view(d, ridge_m=wall_m)
    (v,) = resolved["views"].values()
    dsm = DATASET.model_copy(update={"id": "synthetic-dsm", "layer": Layer.dsm})
    recipe = TerrainInput(role="surface", layer=Layer.dsm, format=ViewFormat.npy,
                          target=TargetGrid(crs="EPSG:4326", resolution=0.00005, unit="deg")).recipe_for(
        dsm, Extent.around(CRS, SITE_X, SITE_Y, 6_000))
    sref = TerrainViewRef.for_recipe(recipe)
    return sref, {sref.view_id: v}


@pytest.mark.parametrize("wall", [0.0, 30.0])
def test_p1812_surface_shadows_but_flat_surface_is_near_free_space(tmp_path, wall):
    dtm_ref, resolved = view(tmp_path, ridge_m=0)
    sref, sviews = surface_view(tmp_path, wall)
    inp = inputs(dtm_ref)
    inp = inp.model_copy(update={"geodata": GeodataInputs(terrain=dtm_ref, surface=sref)})
    resolved = {"views": {**resolved["views"], **sviews}}
    r = run(inp.model_dump(mode="json"), resolved, {"model": "ITU_R_P_1812", "terrain_sampling_m": 10},
            str(tmp_path / f"out{int(wall)}"))
    ds, z = read(r["path"])
    gt = ds.GetGeoTransform()
    def at(dx):
        col = int((SITE_X + dx - gt[0]) / gt[1])
        row = int((gt[3] - SITE_Y) / -gt[5])
        return float(z[row, col])
    east, west = at(3_000), at(-3_000)
    fspl = 20 * math.log10(3.0) + 20 * math.log10(1800) + 32.45
    if wall == 0:
        assert abs(west - fspl) < 10 and abs(east - west) < 1.0
    else:
        assert east > west + 6.0  # receiver behind the wall is shadowed
