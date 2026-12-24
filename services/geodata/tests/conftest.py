"""Synthetic terrain only: a Gaussian hill in a projected test CRS (UTM 31N)."""

import numpy as np
import pytest
from osgeo import gdal, osr

from geodata_service.config import Catalogue
from geodata_service.service import GeodataService
from geodata_service.store import LocalStore

gdal.UseExceptions()

CRS = "EPSG:32631"
# Source raster: 2 m pixels over x 590000–610000, y 5760000–5780000 (20 × 20 km)
X0, Y0, SIZE, RES = 590_000.0, 5_760_000.0, 20_000.0, 2.0
HILL_X, HILL_Y, HILL_H = 600_000.0, 5_770_000.0, 80.0


@pytest.fixture(scope="session")
def source_tif(tmp_path_factory) -> str:
    n = int(SIZE / RES)
    xs = X0 + (np.arange(n) + 0.5) * RES
    ys = Y0 + SIZE - (np.arange(n) + 0.5) * RES
    xx, yy = np.meshgrid(xs, ys)
    z = (HILL_H * np.exp(-(((xx - HILL_X) ** 2 + (yy - HILL_Y) ** 2) / (2 * 1500.0**2)))).astype(np.float32)
    z[100:110, 100:110] = -9999  # a small gap to exercise nodata filling
    path = str(tmp_path_factory.mktemp("src") / "hill.tif")
    ds = gdal.GetDriverByName("GTiff").Create(path, n, n, 1, gdal.GDT_Float32, ["COMPRESS=DEFLATE"])
    ds.SetGeoTransform((X0, RES, 0, Y0 + SIZE, 0, -RES))
    srs = osr.SpatialReference()
    srs.ImportFromEPSG(32631)
    ds.SetProjection(srs.ExportToWkt())
    ds.GetRasterBand(1).SetNoDataValue(-9999)
    ds.GetRasterBand(1).WriteArray(z)
    ds = None
    return path


@pytest.fixture
def catalogue(source_tif) -> Catalogue:
    return Catalogue.model_validate({"datasets": [{
        "dataset": {
            "id": "test-hill-dtm-5m", "layer": "dtm", "crs": CRS, "crs_kind": "projected",
            "vertical_datum": "EPSG:5773", "resolution": 5, "unit": "m",
            "coverage": {"lon_min": 4.0, "lat_min": 51.9, "lon_max": 4.9, "lat_max": 52.2},
            "licence": "synthetic", "priority": 1,
        },
        "fetch": {"kind": "file", "paths": [source_tif]},
    }]})


@pytest.fixture
def store(tmp_path) -> LocalStore:
    return LocalStore(tmp_path / "store")


@pytest.fixture
def service(catalogue, store) -> GeodataService:
    return GeodataService(catalogue, store, workers=2)
