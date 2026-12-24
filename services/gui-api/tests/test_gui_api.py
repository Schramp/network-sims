"""gui-api against a synthetic area: two sources, free-space-like path loss, fake orchestrator."""

import io
import math
from datetime import datetime, timezone

import numpy as np
import pytest
import rasterio
from fastapi.testclient import TestClient
from PIL import Image
from pyproj import Transformer
from rasterio.transform import from_origin

from ns_contracts import Cell, CellId, Estimate
from gui_api.app import create_app

CRS = "EPSG:28992"
SITES = {"a": (84_000.0, 450_000.0), "b": (86_000.0, 450_000.0)}
R, P = 3_000.0, 25.0
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def cell(eci, az, mnc="01"):
    return Cell(id=CellId(mcc="001", mnc=mnc, technology="lte", eci=eci), site_id="x", arfcn=1500,
                frequency_mhz=1835, height_agl_m=Estimate(value=30, source="prior"),
                azimuth_deg=Estimate(value=az, source="operator"), tilt_deg=Estimate(value=4, source="prior"),
                rs_power_dbm=Estimate(value=18, source="prior"), valid_from=T0).model_dump(mode="json")


def write_pl(path, x, y):
    x0, y1 = math.floor((x - R) / P) * P, math.ceil((y + R) / P) * P
    n = int(2 * R / P) + 1
    xs = x0 + (np.arange(n) + 0.5) * P
    ys = y1 - (np.arange(n) + 0.5) * P
    d = np.hypot(*np.meshgrid(xs - x, ys - y)) / 1000
    pl = (32.45 + 20 * np.log10(np.maximum(d, 0.01)) + 20 * np.log10(1835)).astype(np.float32)
    pl[d * 1000 > R] = -9999
    with rasterio.open(path, "w", driver="GTiff", width=n, height=n, count=1, dtype="float32", crs=CRS,
                       transform=from_origin(x0, y1, P, P), nodata=-9999) as ds:
        ds.write(pl, 1)


class FakeOrch:
    def __init__(self, tmp):
        self.manifest_ = []
        for name, (x, y) in SITES.items():
            path = tmp / f"{name}.tif"
            write_pl(path, x, y)
            cells = [cell(1, 90), cell(2, 270)] if name == "a" else [cell(3, 270), cell(4, 90, mnc="02")]
            self.manifest_.append({"job_id": f"sha256:{name * 64}", "status": "done",
                                   "source": {"site_id": name, "x": x, "y": y, "height_agl_m": 30,
                                              "frequency_mhz": 1835},
                                   "cells": cells,
                                   "result": {"artefacts": [{"uri": path.as_uri()}]}})
        self.status = {"area_id": "sha256:area", "name": "t", "jobs": {"done": 2},
                       "plan": {"analysis_crs": CRS, "jobs": 2, "cells": 4},
                       "params": {"max_range_m": R, "receiver_height_m": 1.5}}

    def areas(self):
        return [self.status]

    def area(self, area_id):
        if area_id != "sha256:area":
            raise KeyError(area_id)
        return self.status

    def manifest(self, area_id):
        return self.manifest_


@pytest.fixture
def client(tmp_path):
    return TestClient(create_app(FakeOrch(tmp_path), overrides_dir=str(tmp_path / "ov")))


def ll(x, y):
    return Transformer.from_crs(CRS, "EPSG:4326", always_xy=True).transform(x, y)


def lonlat_tile(lon, lat, z):
    n = 1 << z
    x = int((lon + 180) / 360 * n)
    y = int((1 - math.asinh(math.tan(math.radians(lat))) / math.pi) / 2 * n)
    return x, y


def test_point_strongest_cell_and_operator_filter(client):
    lon, lat = ll(85_000, 450_000)  # between a and b
    r = client.get("/api/areas/sha256:area/point", params={"lon": lon, "lat": lat, "mnc": "01"}).json()
    keys = [c["key"] for c in r["cells"]]
    # a's east cell (1) and b's west cell (3) face the point, equal distance -> both on top
    assert set(keys[:2]) == {"001-01-1", "001-01-3"} and "001-02-4" not in keys
    assert r["margin_db"] == pytest.approx(0, abs=0.2)


def test_tiles_render_and_cover_the_sites(client):
    lon, lat = ll(85_000, 450_000)
    x, y = lonlat_tile(lon, lat, 13)
    for layer in ("best", "rsrp", "margin", "count"):
        r = client.get(f"/api/areas/sha256:area/tiles/{layer}/13/{x}/{y}.png", params={"mnc": "01"})
        assert r.status_code == 200, r.text
        img = np.asarray(Image.open(io.BytesIO(r.content)))
        assert img.shape == (256, 256, 4) and (img[..., 3] > 0).mean() > 0.3
    r = client.get(f"/api/areas/sha256:area/tiles/cell/13/{x}/{y}.png", params={"cell": "001-02-4"})
    assert r.status_code == 200
    assert client.get(f"/api/areas/sha256:area/tiles/nope/13/{x}/{y}.png").status_code == 404


def test_overrides_change_result_without_simulation(client):
    lon, lat = ll(85_000, 450_000)
    put = client.put("/api/overrides", json={"area_id": "sha256:area",
                                             "cells": {"001-01-1": {"azimuth_deg": 270}}})  # turn away
    ov = put.json()["ov"]
    r = client.get("/api/areas/sha256:area/point", params={"lon": lon, "lat": lat, "mnc": "01", "ov": ov}).json()
    assert r["cells"][0]["key"] == "001-01-3" and r["margin_db"] > 10
    cells = {c["key"]: c for c in client.get("/api/areas/sha256:area/cells", params={"ov": ov}).json()}
    assert cells["001-01-1"]["azimuth_deg"] == 270
    bad = client.put("/api/overrides", json={"area_id": "sha256:area", "cells": {"001-01-1": {"height_agl_m": 10}}})
    assert bad.status_code == 422 and "new propagation" in bad.text


def test_areas_listing(client):
    assert client.get("/api/areas").json()[0]["area_id"] == "sha256:area"
    a = client.get("/api/areas/sha256:area").json()
    assert a["operators"] == ["01", "02"] and a["complete"]
    assert client.get("/api/areas/sha256:nope").status_code == 404
