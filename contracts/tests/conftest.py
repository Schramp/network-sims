from datetime import datetime, timezone

import pytest

from ns_contracts import (
    BBox,
    Cell,
    CellId,
    Estimate,
    Extent,
    GridSpec,
    Layer,
    Position,
    Source,
    TargetGrid,
    TerrainDataset,
    TerrainInput,
    ViewFormat,
    analysis_crs,
)

# Synthetic site near Ypenburg; no real operator data in tests.
SITE = Position(lon=4.3584, lat=52.0454)
# Same point in the national grid of the test dataset (projection is done by the geodata library).
SITE_X, SITE_Y = 84_420.0, 451_290.0


@pytest.fixture
def national_dtm() -> TerrainDataset:
    """A projected national LiDAR DTM (here: shaped like AHN in RD New / NAP)."""
    return TerrainDataset(
        id="ahn5-dtm-5m", layer=Layer.dtm, crs="EPSG:28992", crs_kind="projected",
        vertical_datum="EPSG:5709", resolution=5, unit="m",
        coverage=BBox(lon_min=3.2, lat_min=50.7, lon_max=7.3, lat_max=53.6), licence="CC0", priority=10,
    )


@pytest.fixture
def global_dem() -> TerrainDataset:
    return TerrainDataset(
        id="copernicus-glo30-2024-dtm", layer=Layer.dtm, crs="EPSG:4326", crs_kind="geographic",
        vertical_datum="EPSG:3855", resolution=1 / 3600, unit="deg",
        coverage=BBox(lon_min=-180, lat_min=-90, lon_max=180, lat_max=90), licence="Copernicus DEM licence",
    )


@pytest.fixture
def crs(national_dtm) -> str:
    return analysis_crs(national_dtm, SITE)


@pytest.fixture
def grid(crs) -> GridSpec:
    return GridSpec.covering(crs, 70_000, 440_000, 100_000, 465_000, pixel_size_m=5)


@pytest.fixture
def signalserver_input() -> TerrainInput:
    return TerrainInput(
        layer=Layer.dtm,
        format=ViewFormat.esri_ascii,
        target=TargetGrid(crs="EPSG:4326", resolution=0.000045, unit="deg"),
    )


@pytest.fixture
def cell() -> Cell:
    return Cell(
        id=CellId(mcc="204", mnc="99", technology="lte", eci=123456),
        site_id="synthetic-1",
        pci=101,
        arfcn=1500,
        frequency_mhz=1815.0,
        height_agl_m=Estimate(value=30, source=Source.prior, dist="normal", spread=5),
        azimuth_deg=Estimate(value=120, source=Source.operator),
        tilt_deg=Estimate(value=4, source=Source.derived, dist="uniform", spread=2),
        rs_power_dbm=Estimate(value=18, source=Source.public_register),
        valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


@pytest.fixture
def site_extent(crs) -> Extent:
    return Extent.around(crs, SITE_X, SITE_Y, 15_000)
