"""Terrain views: build a TerrainViewRecipe from canonical tiles.

Output per view, under the view id (= recipe hash):
  views/<hex>.<ext>   the view itself (cog .tif, esri-ascii .asc, npy .npy)
  views/<hex>.json    metadata: recipe, ArtefactRef (byte hash), grid, tiles used, tool versions
"""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

import numpy as np
from osgeo import gdal, osr

from ns_contracts import ArtefactRef, TerrainViewRecipe, ViewFormat, bytes_id
from ns_contracts.artefacts import ArtefactKind

from .config import Catalogue
from ns_store import Store
from .tiles import COG_OPTIONS, NODATA, ensure_tile, tile_key, tiles_for_bounds

gdal.UseExceptions()

FORMATS = {
    ViewFormat.cog: ("tif", "image/tiff; application=geotiff; profile=cloud-optimized"),
    ViewFormat.esri_ascii: ("asc", "text/plain; format=esri-ascii-grid"),
    ViewFormat.npy: ("npy", "application/x-npy"),
}


class ViewError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def tool_versions() -> dict[str, str]:
    return {"gdal": gdal.__version__}


def _hex(view_id: str) -> str:
    return view_id.split(":", 1)[1]


def view_keys(view_id: str, fmt: ViewFormat) -> tuple[str, str]:
    ext = FORMATS[fmt][0] if fmt in FORMATS else "bin"
    return f"views/{_hex(view_id)}.{ext}", f"views/{_hex(view_id)}.json"


def load_view_meta(store: Store, view_id: str) -> dict | None:
    key = f"views/{_hex(view_id)}.json"
    if not store.exists(key):
        return None
    return json.loads(store.local_path(key).read_text())


def _srs(code: str) -> osr.SpatialReference:
    s = osr.SpatialReference()
    s.SetFromUserInput(code)
    s.SetAxisMappingStrategy(osr.OAMS_TRADITIONAL_GIS_ORDER)
    return s


def _bounds_in(src_crs: str, dst_crs: str, b: tuple[float, float, float, float], n: int = 21):
    """Envelope of box ``b`` (src CRS) in dst CRS, edges densified."""
    if src_crs == dst_crs:
        return b
    ct = osr.CoordinateTransformation(_srs(src_crs), _srs(dst_crs))
    x0, y0, x1, y1 = b
    pts = []
    for k in range(n):
        t = k / (n - 1)
        pts += [(x0 + t * (x1 - x0), y0), (x0 + t * (x1 - x0), y1), (x0, y0 + t * (y1 - y0)), (x1, y0 + t * (y1 - y0))]
    out = [ct.TransformPoint(x, y)[:2] for x, y in pts]
    xs, ys = [p[0] for p in out], [p[1] for p in out]
    return min(xs), min(ys), max(xs), max(ys)


def build_view(recipe: TerrainViewRecipe, catalogue: Catalogue, store: Store) -> dict:
    """Build (or return the existing) view. Returns its metadata dict."""
    view_id = recipe.view_id
    existing = load_view_meta(store, view_id)
    if existing:
        return existing

    try:
        entry = catalogue.get(recipe.dataset)
    except KeyError:
        raise ViewError("invalid_input", f"unknown dataset {recipe.dataset}")
    ds = entry.dataset
    if ds.layer is not recipe.layer:
        raise ViewError("invalid_input", f"dataset {ds.id} is {ds.layer.value}, recipe asks {recipe.layer.value}")
    if recipe.format not in FORMATS:
        raise ViewError("unsupported_option", f"format {recipe.format.value} not implemented yet")
    target = recipe.target
    assert target is not None  # raster formats always have a target (contract validation)
    if target.vertical_datum not in ("native", ds.vertical_datum):
        raise ViewError("unsupported_option", "vertical datum conversion not implemented yet; use 'native'")
    mine = tool_versions()
    for tool, v in recipe.tool_versions.items():
        if mine.get(tool) != v:
            raise ViewError("unsupported_option", f"recipe pins {tool} {v}, service has {mine.get(tool)}")

    ext = recipe.extent
    margin = 4 * ds.resolution
    bx0, by0, bx1, by1 = _bounds_in(ext.crs, ds.crs, (ext.x_min, ext.y_min, ext.x_max, ext.y_max))
    tiles = tiles_for_bounds(entry, bx0 - margin, by0 - margin, bx1 + margin, by1 + margin)
    paths, used = [], []
    for i, j in tiles:
        p = ensure_tile(entry, i, j, store)
        if p is not None:
            paths.append(str(p))
            used.append(tile_key(ds.id, i, j))
    if not paths:
        raise ViewError("out_of_area", f"dataset {ds.id} has no data in the requested extent")

    view_key, meta_key = view_keys(view_id, recipe.format)
    suffix, media_type = FORMATS[recipe.format]
    with tempfile.TemporaryDirectory() as td:
        td = Path(td)
        vrt = gdal.BuildVRT(str(td / "tiles.vrt"), paths, srcNodata=NODATA, VRTNodata=NODATA)
        warped = gdal.Warp(
            str(td / "warped.tif"), vrt, format="GTiff",
            dstSRS=target.crs,
            outputBounds=(ext.x_min, ext.y_min, ext.x_max, ext.y_max), outputBoundsSRS=ext.crs,
            xRes=target.resolution, yRes=target.resolution, targetAlignedPixels=True,
            resampleAlg=recipe.resampling, srcNodata=NODATA, dstNodata=NODATA,
            outputType=gdal.GDT_Float32, multithread=True,
        )
        vrt = None
        band = warped.GetRasterBand(1)
        if recipe.nodata_fill:
            kind, _, dist = recipe.nodata_fill.partition("-")
            if kind != "fillnodata" or not dist.isdigit():
                raise ViewError("unsupported_option", f"nodata_fill {recipe.nodata_fill!r}")
            with gdal.config_options({"CPL_TMPDIR": str(td)}):  # large rasters spill work files
                gdal.FillNodata(band, None, int(dist), 0)
        gt = warped.GetGeoTransform()
        width, height = warped.RasterXSize, warped.RasterYSize
        out = td / f"view.{suffix}"
        if recipe.format is ViewFormat.cog:
            gdal.Translate(str(out), warped, format="COG", creationOptions=COG_OPTIONS)
        elif recipe.format is ViewFormat.esri_ascii:
            gdal.Translate(str(out), warped, format="AAIGrid", creationOptions=["DECIMAL_PRECISION=2"])
        elif recipe.format is ViewFormat.npy:
            np.save(out, band.ReadAsArray().astype(np.float32), allow_pickle=False)
        band = warped = None

        artefact = ArtefactRef(
            id=bytes_id(out.read_bytes()), uri=store.uri(view_key), media_type=media_type,
            bytes=out.stat().st_size, kind=ArtefactKind.terrain_view,
        )
        meta = {
            "view_id": view_id,
            "recipe": recipe.model_dump(mode="json", exclude_none=True),
            "artefact": artefact.model_dump(mode="json", exclude_none=True),
            "grid": {"crs": target.crs, "geotransform": list(gt), "width": width, "height": height,
                     "nodata": NODATA, "vertical_datum": ds.vertical_datum if target.vertical_datum == "native"
                     else target.vertical_datum},
            "tiles": used,
            "built_with": mine,
        }
        meta_file = td / "meta.json"
        meta_file.write_text(json.dumps(meta, indent=2, sort_keys=True))
        store.put(view_key, out)
        store.put(meta_key, meta_file)  # meta last: its presence means the view is complete
    return meta
