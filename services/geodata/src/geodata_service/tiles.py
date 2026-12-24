"""Canonical tiles: immutable COG tiles per dataset, in the dataset's own CRS.

Tile (i, j) covers [i·s, (i+1)·s) × [j·s, (j+1)·s) in dataset units, s = entry.tile_size.
A tile without any data (sea, outside the source) is recorded with an ``.empty``
marker so it is not fetched again.
"""

from __future__ import annotations

import glob
import logging
import math
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

import numpy as np
from osgeo import gdal

from .config import DatasetEntry, FileFetch, UrlTemplateFetch, WcsFetch
from ns_store import Store

gdal.UseExceptions()
log = logging.getLogger(__name__)

NODATA = -9999.0
COG_OPTIONS = ["COMPRESS=DEFLATE", "PREDICTOR=YES", "BLOCKSIZE=512", "OVERVIEWS=NONE"]


def tile_key(dataset_id: str, i: int, j: int, ext: str = "tif") -> str:
    return f"canonical/{dataset_id}/{i}_{j}.{ext}"


def tiles_for_bounds(entry: DatasetEntry, x0: float, y0: float, x1: float, y1: float) -> list[tuple[int, int]]:
    s = entry.tile_size
    eps = 1e-9 * s
    return [
        (i, j)
        for i in range(math.floor(x0 / s), math.ceil(x1 / s - eps))
        for j in range(math.floor(y0 / s), math.ceil(y1 / s - eps))
    ]


def ensure_tile(entry: DatasetEntry, i: int, j: int, store: Store) -> Path | None:
    """Local path of canonical tile (i, j), fetching it once if needed; None if it has no data."""
    key, empty = tile_key(entry.dataset.id, i, j), tile_key(entry.dataset.id, i, j, "empty")
    if store.exists(key):
        return store.local_path(key)
    if store.exists(empty):
        return None
    with tempfile.TemporaryDirectory() as td:
        out = Path(td) / "tile.tif"
        has_data = _fetch(entry, i, j, out, Path(td))
        if not has_data:
            marker = Path(td) / "empty"
            marker.write_text("")
            store.put(empty, marker)
            return None
        store.put(key, out)
    return store.local_path(key)


def _fetch(entry: DatasetEntry, i: int, j: int, out: Path, work: Path) -> bool:
    f = entry.fetch
    if isinstance(f, WcsFetch):
        return _fetch_wcs(entry, f, i, j, out, work)
    if isinstance(f, UrlTemplateFetch):
        return _fetch_url_template(entry, f, i, j, out)
    if isinstance(f, FileFetch):
        return _fetch_file(entry, f, i, j, out, work)
    raise TypeError(f"unknown fetch kind {f!r}")


def _tile_bounds(entry: DatasetEntry, i: int, j: int) -> tuple[float, float, float, float]:
    s = entry.tile_size
    return i * s, j * s, (i + 1) * s, (j + 1) * s


def _to_canonical(src: str | gdal.Dataset, entry: DatasetEntry, i: int, j: int, out: Path,
                  src_nodata: float | None = None) -> bool:
    """Warp a source onto the exact tile lattice, Float32, NODATA; write COG. False if no data."""
    x0, y0, x1, y1 = _tile_bounds(entry, i, j)
    res = entry.dataset.resolution
    mem = gdal.Warp(
        "", src, format="MEM", dstSRS=entry.dataset.crs, outputBounds=(x0, y0, x1, y1),
        xRes=res, yRes=res, resampleAlg="near", outputType=gdal.GDT_Float32,
        srcNodata=src_nodata, dstNodata=NODATA, multithread=True,
    )
    arr = mem.GetRasterBand(1).ReadAsArray()
    if not np.any(arr != NODATA):
        return False
    gdal.Translate(str(out), mem, format="COG", creationOptions=COG_OPTIONS)
    return True


def _download(url: str, dst: Path, retries: int = 4) -> None:
    for attempt in range(retries):
        try:
            with urllib.request.urlopen(url, timeout=300) as r, open(dst, "wb") as fh:
                while chunk := r.read(1 << 20):
                    fh.write(chunk)
            return
        except (urllib.error.URLError, TimeoutError) as e:
            if isinstance(e, urllib.error.HTTPError) and 400 <= e.code < 500:
                raise
            if attempt == retries - 1:
                raise
            time.sleep(2 ** attempt)


def _fetch_wcs(entry: DatasetEntry, f: WcsFetch, i: int, j: int, out: Path, work: Path) -> bool:
    x0, y0, x1, y1 = _tile_bounds(entry, i, j)
    res = entry.dataset.resolution
    chunk = f.max_request_px * res
    scale = f.native_resolution / res
    parts = []
    y = y0
    while y < y1:
        x = x0
        while x < x1:
            cx1, cy1 = min(x + chunk, x1), min(y + chunk, y1)
            url = (
                f"{f.url}?SERVICE=WCS&VERSION=2.0.1&REQUEST=GetCoverage&COVERAGEID={f.coverage_id}"
                f"&SUBSET={f.axis_x}({x:.3f},{cx1:.3f})&SUBSET={f.axis_y}({y:.3f},{cy1:.3f})"
                f"&FORMAT=image/tiff&SCALEFACTOR={scale:g}"
            )
            p = work / f"part_{len(parts)}.tif"
            _download(url, p)
            parts.append(str(p))
            x = cx1
        y = cy1
    vrt = gdal.BuildVRT(str(work / "parts.vrt"), parts, srcNodata=f.nodata)
    ok = _to_canonical(vrt, entry, i, j, out, src_nodata=f.nodata)
    vrt = None
    return ok


def _fetch_url_template(entry: DatasetEntry, f: UrlTemplateFetch, i: int, j: int, out: Path) -> bool:
    lon, lat = round(i * f.tile_size), round(j * f.tile_size)
    url = f.url.format(ns="N" if lat >= 0 else "S", lat=abs(lat), ew="E" if lon >= 0 else "W", lon=abs(lon))
    try:
        req = urllib.request.Request(url, method="HEAD")
        urllib.request.urlopen(req, timeout=60).close()
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):  # no tile there (e.g. open sea)
            return False
        raise
    return _to_canonical(f"/vsicurl/{url}", entry, i, j, out)


def _fetch_file(entry: DatasetEntry, f: FileFetch, i: int, j: int, out: Path, work: Path) -> bool:
    paths = sorted(p for pattern in f.paths for p in glob.glob(pattern))
    if not paths:
        raise FileNotFoundError(f"no files match {f.paths}")
    vrt = gdal.BuildVRT(str(work / "src.vrt"), paths)
    ok = _to_canonical(vrt, entry, i, j, out)
    vrt = None
    return ok
