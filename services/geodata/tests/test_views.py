import threading

import numpy as np
import pytest
from osgeo import gdal

from conftest import CRS, HILL_H, HILL_X, HILL_Y
from geodata_service.tiles import ensure_tile, tile_key, tiles_for_bounds
from geodata_service.views import ViewError, build_view
from ns_contracts import Extent, Layer, TargetGrid, TerrainInput, ViewFormat


def recipe(catalogue, fmt=ViewFormat.esri_ascii, target=None, radius=4_000):
    ds = catalogue.datasets[0].dataset
    target = target or TargetGrid(crs="EPSG:4326", resolution=0.0001, unit="deg")
    return TerrainInput(layer=Layer.dtm, format=fmt, target=target).recipe_for(
        ds, Extent.around(CRS, HILL_X, HILL_Y, radius)
    )


def test_canonical_tiles_on_lattice(catalogue, store):
    entry = catalogue.datasets[0]
    assert entry.tile_size == 10_000  # 2000 px × 5 m
    tiles = tiles_for_bounds(entry, 595_000, 5_765_000, 605_000, 5_775_000)
    assert tiles == [(59, 576), (59, 577), (60, 576), (60, 577)]
    p = ensure_tile(entry, 60, 577, store)
    ds = gdal.Open(str(p))
    gt = ds.GetGeoTransform()
    assert gt == (600_000.0, 5.0, 0.0, 5_780_000.0, 0.0, -5.0)
    assert (ds.RasterXSize, ds.RasterYSize) == (2000, 2000)
    # second call reuses the stored tile
    assert ensure_tile(entry, 60, 577, store) == p


def test_tile_without_data_gets_empty_marker(catalogue, store):
    entry = catalogue.datasets[0]
    assert ensure_tile(entry, 10, 10, store) is None
    assert store.exists(tile_key(entry.dataset.id, 10, 10, "empty"))


def test_esri_ascii_view_in_wgs84(catalogue, store):
    r = recipe(catalogue)
    meta = build_view(r, catalogue, store)
    assert meta["view_id"] == r.view_id
    assert meta["grid"]["crs"] == "EPSG:4326" and meta["grid"]["vertical_datum"] == "EPSG:5773"
    ds = gdal.Open(str(store.local_path(f"views/{r.view_id[7:]}.asc")))
    gt = ds.GetGeoTransform()
    assert gt[1] == pytest.approx(0.0001) and gt[5] == pytest.approx(-0.0001)
    z = ds.GetRasterBand(1).ReadAsArray()
    assert z.max() == pytest.approx(HILL_H, abs=1.0)
    assert not np.any(z == -9999)  # extent fully inside the source, gap filled


def test_cog_view_in_analysis_crs_is_aligned(catalogue, store):
    r = recipe(catalogue, ViewFormat.cog, TargetGrid(crs=CRS, resolution=10, unit="m"))
    meta = build_view(r, catalogue, store)
    gt = meta["grid"]["geotransform"]
    ext = r.extent
    assert (gt[0], gt[3]) == (ext.x_min, ext.y_max)
    assert meta["grid"]["width"] == (ext.x_max - ext.x_min) / 10


def test_rebuild_is_byte_identical(catalogue, store, tmp_path):
    from geodata_service.store import LocalStore

    r = recipe(catalogue)
    a = build_view(r, catalogue, store)["artefact"]["id"]
    b = build_view(r, catalogue, LocalStore(tmp_path / "other"))["artefact"]["id"]
    assert a == b


def test_npy_view(catalogue, store):
    r = recipe(catalogue, ViewFormat.npy, TargetGrid(crs=CRS, resolution=25, unit="m"))
    meta = build_view(r, catalogue, store)
    z = np.load(store.local_path(f"views/{r.view_id[7:]}.npy"))
    assert z.shape == (meta["grid"]["height"], meta["grid"]["width"]) and z.dtype == np.float32


def test_unsupported_format_and_datum(catalogue, store):
    with pytest.raises(ViewError) as e:
        build_view(recipe(catalogue, ViewFormat.sdf), catalogue, store)
    assert e.value.code == "unsupported_option"
    t = TargetGrid(crs="EPSG:4326", resolution=0.0001, unit="deg", vertical_datum="EPSG:3855")
    with pytest.raises(ViewError):
        build_view(recipe(catalogue, target=t), catalogue, store)


def test_pinned_tool_version_must_match(catalogue, store):
    r = recipe(catalogue).model_copy(update={"tool_versions": {"gdal": "0.0.1"}})
    with pytest.raises(ViewError):
        build_view(r, catalogue, store)


def test_out_of_area(catalogue, store):
    ds = catalogue.datasets[0].dataset
    far = TerrainInput(layer=Layer.dtm, format=ViewFormat.cog, target=TargetGrid(crs=CRS, resolution=10, unit="m"))
    with pytest.raises(ViewError) as e:
        build_view(far.recipe_for(ds, Extent.around(CRS, 300_000, 5_000_000, 1_000)), catalogue, store)
    assert e.value.code == "out_of_area"
