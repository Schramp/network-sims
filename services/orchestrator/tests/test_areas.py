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
DSM = DTM.model_copy(update={"id": "test-dsm-5m", "layer": Layer.dsm})
_TARGET = TargetGrid(crs="EPSG:4326", resolution=0.00005, unit="deg")
INFO = ComponentInfo(
    role="propagation", implementation="fake-sim", version="1.0", contract_version="0.3.0",
    job_types=["propagation.v1"],
    terrain_inputs=[TerrainInput(role="terrain", layer=Layer.dtm, format="npy", target=_TARGET),
                    TerrainInput(role="surface", layer=Layer.dsm, format="npy", target=_TARGET,
                                 only_for_options={"model": ["P1812"]})],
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
    return {"dtm": DTM, "dsm": DSM}[layer], "EPSG:28992"


def test_sectors_merged_per_source():
    plan = plan_area(area(), INFO, select, {"gdal": "3.10.3"})
    assert len(plan.jobs) == 3
    sizes = sorted(len(j.cells) for j in plan.jobs)
    assert sizes == [1, 2, 3]
    assert plan.analysis_crs == "EPSG:28992"
    for j in plan.jobs:
        inp = j.request.inputs
        g, w = inp["target"]["grid"], inp["target"]["window"]
        assert inp["geodata"]["terrain"]["recipe"]["dataset"] == "test-dtm-5m"
        assert 400 <= g["width"] <= 401 and 400 <= g["height"] <= 401  # own grid: 2 x 5 km / 25 m, snapped
        assert (w["col_off"], w["row_off"], w["width"], w["height"]) == (0, 0, g["width"], g["height"])
        # on the lattice, inside the area grid: composites need no resampling
        assert g["x_min"] % 25 == 0 and g["y_max"] % 25 == 0
        assert plan.grid.x_min <= g["x_min"] and g["x_min"] + 25 * g["width"] <= plan.grid.x_max
        assert plan.grid.y_max >= g["y_max"] and g["y_max"] - 25 * g["height"] >= plan.grid.y_min


def test_plan_is_deterministic_and_rejects_unknown_site():
    a = plan_area(area(), INFO, select, {"gdal": "3.10.3"})
    b = plan_area(area(), INFO, select, {"gdal": "3.10.3"})
    assert [j.request for j in a.jobs] == [j.request for j in b.jobs] and a.area_id == b.area_id
    bad = area()
    bad = bad.model_copy(update={"cells": bad.cells + [cell("nope", 9, 0, 1835)]})
    with pytest.raises(ValueError, match="unknown sites"):
        plan_area(bad, INFO, select, {})


def test_jobs_independent_of_area():
    """Same source in a different area (other sites, other name) -> same job id."""
    full = plan_area(area(), INFO, select, {"gdal": "3.10.3"})
    small_req = area()
    small_req = small_req.model_copy(update={"name": "other", "cells": [c for c in small_req.cells if c.site_id == "s1"]})
    small = plan_area(small_req, INFO, select, {"gdal": "3.10.3"})
    assert small.grid != full.grid and small.area_id != full.area_id
    full_ids = {j.source["site_id"] + str(j.source["frequency_mhz"]): j.request for j in full.jobs}
    for j in small.jobs:
        assert j.request == full_ids[j.source["site_id"] + str(j.source["frequency_mhz"])]
    # site naming does not matter either: rename s1 -> "mast-A"
    renamed = small_req.model_copy(update={
        "sites": [s.model_copy(update={"id": "mast-A"}) if s.id == "s1" else s for s in small_req.sites],
        "cells": [c.model_copy(update={"site_id": "mast-A"}) for c in small_req.cells]})
    r = plan_area(renamed, INFO, select, {"gdal": "3.10.3"})
    assert sorted(j.request.model_dump_json() for j in r.jobs) == sorted(j.request.model_dump_json() for j in small.jobs)
    assert {j.source["site_id"] for j in r.jobs} == {"mast-A"}


def test_surface_only_when_model_needs_it():
    plain = plan_area(area(), INFO, select, {"gdal": "3.10.3"})
    assert all("surface" not in j.request.inputs["geodata"] for j in plain.jobs)
    p1812 = plan_area(area(options={"model": "P1812"}), INFO, select, {"gdal": "3.10.3"})
    for j in p1812.jobs:
        g = j.request.inputs["geodata"]
        assert g["surface"]["recipe"]["dataset"] == "test-dsm-5m"
        assert g["surface"]["recipe"]["extent"] == g["terrain"]["recipe"]["extent"]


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
        listed = c.get("/areas").json()
        assert [x["area_id"] for x in listed] == [a["area_id"]] and listed[0]["jobs"] == {"queued": 3}
        st = c.get(f"/areas/{a['area_id']}").json()
        assert st["params"]["max_range_m"] == 5000 and "cells" not in st["params"]
