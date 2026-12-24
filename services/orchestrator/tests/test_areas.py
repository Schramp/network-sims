"""Area planning (no database) and the /areas endpoints (database)."""

from datetime import datetime, timezone

import pytest

from ns_contracts import (
    BBox, Cell, CellId, ComponentInfo, Estimate, Layer, Position, Site, TerrainDataset, TerrainInput, TargetGrid,
)
from orchestrator.areas import AreaRequest, plan_area

DTM = TerrainDataset(id="test-dtm-5m", layer=Layer.dtm, crs="EPSG:28992", crs_kind="projected",
                     vertical_datum="EPSG:5709", resolution=5, unit="m",
                     coverage=BBox(lon_min=3.2, lat_min=50.7, lon_max=7.3, lat_max=53.6), licence="CC0")
INFO = ComponentInfo(
    role="propagation", implementation="fake-sim", version="1.0", contract_version="0.2.0",
    job_types=["propagation.v1"],
    terrain_inputs=[TerrainInput(role="terrain", layer=Layer.dtm, format="npy",
                                 target=TargetGrid(crs="EPSG:4326", resolution=0.00005, unit="deg"))],
)
T0 = datetime(2026, 1, 1, tzinfo=timezone.utc)


def cell(site: str, eci: int, az: float, freq: float, h: float = 30.0) -> Cell:
    return Cell(id=CellId(mcc="001", mnc="01", technology="lte", eci=eci), site_id=site, arfcn=int(freq),
                frequency_mhz=freq, height_agl_m=Estimate(value=h, source="prior"),
                azimuth_deg=Estimate(value=az, source="operator"), tilt_deg=Estimate(value=4, source="prior"),
                rs_power_dbm=Estimate(value=18, source="prior"), valid_from=T0)


def area(**kw) -> AreaRequest:
    sites = [Site(id="s1", position=Position(lon=4.3584, lat=52.0454)),
             Site(id="s2", position=Position(lon=4.3700, lat=52.0500))]
    cells = [cell("s1", 1, 0, 1835), cell("s1", 2, 120, 1835), cell("s1", 3, 240, 1835),  # one source
             cell("s1", 4, 0, 806), cell("s1", 5, 120, 806),                                # second band
             cell("s2", 6, 90, 1835, h=12)]
    return AreaRequest(name="test", sites=sites, cells=cells, implementation="fake-sim", **kw)


def select(layer, pos):
    assert layer == "dtm"
    return DTM, "EPSG:28992"


def test_sectors_merged_per_source():
    plan = plan_area(area(), INFO, select, {"gdal": "3.10.3"})
    assert len(plan.jobs) == 3
    sizes = sorted(len(j.cells) for j in plan.jobs)
    assert sizes == [1, 2, 3]
    assert plan.analysis_crs == "EPSG:28992"
    for j in plan.jobs:
        inp = j.request.inputs
        assert inp["target"]["grid"] == plan.grid.model_dump(mode="json")  # one shared grid
        assert inp["geodata"]["terrain"]["recipe"]["dataset"] == "test-dtm-5m"
        w = inp["target"]["window"]
        assert 400 <= w["width"] <= 401 and 400 <= w["height"] <= 401  # 2 x 5 km / 25 m, snapped outward


def test_plan_is_deterministic_and_rejects_unknown_site():
    a = plan_area(area(), INFO, select, {"gdal": "3.10.3"})
    b = plan_area(area(), INFO, select, {"gdal": "3.10.3"})
    assert [j.request for j in a.jobs] == [j.request for j in b.jobs] and a.area_id == b.area_id
    bad = area()
    bad = bad.model_copy(update={"cells": bad.cells + [cell("nope", 9, 0, 1835)]})
    with pytest.raises(ValueError, match="unknown sites"):
        plan_area(bad, INFO, select, {})


class FakeGeo:
    def select(self, layer, pos):
        return select(layer, pos)

    def tool_versions(self):
        return {"gdal": "3.10.3"}


def test_area_endpoints(queue):
    from fastapi.testclient import TestClient

    from orchestrator.app import create_app

    with TestClient(create_app(queue, sweep_seconds=0, geodata=FakeGeo())) as c:
        body = area().model_dump(mode="json")
        assert c.post("/areas", json=body).status_code == 422  # nobody registered fake-sim
        assert c.post("/registry", json=INFO.model_dump(mode="json")).status_code == 204
        r = c.post("/areas", json=body)
        assert r.status_code == 202, r.text
        a = r.json()
        assert a["plan"]["jobs"] == 3 and a["jobs"] == {"queued": 3}
        assert c.post("/areas", json=body).json()["area_id"] == a["area_id"]  # idempotent
        m = c.get(f"/areas/{a['area_id']}/manifest").json()
        assert sorted(len(x["cells"]) for x in m) == [1, 2, 3]
        assert c.get("/registry").json()[0]["implementation"] == "fake-sim"
