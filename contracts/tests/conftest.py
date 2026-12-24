from datetime import datetime, timezone

import pytest

from ns_contracts import (
    Cell,
    CellId,
    Estimate,
    Extent,
    GridSpec,
    Source,
    TargetGrid,
    TerrainInput,
    Layer,
    ViewFormat,
)
from ns_contracts.grid import RD_NEW

# Synthetic site near Ypenburg; no real operator data in tests.
SITE_LON, SITE_LAT = 4.3584, 52.0454
SITE_X, SITE_Y = 84_420.0, 451_290.0  # same point in RD New (projection is done by geodata, not here)


@pytest.fixture
def grid() -> GridSpec:
    return GridSpec.covering(RD_NEW, 70_000, 440_000, 100_000, 465_000, pixel_size_m=5)


@pytest.fixture
def signalserver_input() -> TerrainInput:
    return TerrainInput(
        layer=Layer.ahn_dtm,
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
        rs_power_dbm=Estimate(value=18, source=Source.prior),
        valid_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )


@pytest.fixture
def site_extent() -> Extent:
    return Extent.around(RD_NEW, SITE_X, SITE_Y, 15_000)
