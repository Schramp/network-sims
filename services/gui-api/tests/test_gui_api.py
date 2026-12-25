"""gui-api against a synthetic area: two sources, free-space-like path loss, fake orchestrator."""

import io
import json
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


def test_tile_keys_change_only_with_what_affects_the_tile(tmp_path):
    from gui_api.data import AreaStore, PathLossCache, read_cog
    from gui_api.tiles import TileEngine

    reads = []

    def counting_reader(path):
        reads.append(path)
        return read_cog(path)

    cache = PathLossCache(max_items=0, reader=counting_reader)  # no path loss caching: count every read
    area = AreaStore(FakeOrch(tmp_path)).get("sha256:area")
    eng = TileEngine(cache)
    lon, lat = ll(84_000, 450_000)  # site a; b is 2 km east, inside range -> both overlap
    x, y = lonlat_tile(lon, lat, 15)
    k_best = eng.key(area, "best", 15, x, y, "01", None, 6, None)
    k_rsrp = eng.key(area, "rsrp", 15, x, y, "01", None, 6, None)
    assert k_best[0] == k_rsrp[0] and k_best[1] != k_rsrp[1]  # same composite, different colouring
    eng.png(area, "best", 15, x, y, "01")
    n = len(reads)
    eng.png(area, "rsrp", 15, x, y, "01")
    eng.png(area, "margin", 15, x, y, "01")
    assert len(reads) == n and len(eng.composites._d) == 1  # layer switch: no new computation
    # an edit of another operator's cell leaves operator 01 tiles valid; an own cell's edit does not
    assert eng.key(area, "best", 15, x, y, "01", None, 6, {"001-02-4": {"azimuth_deg": 0}})[1] == k_best[1]
    assert eng.key(area, "best", 15, x, y, "01", None, 6, {"001-01-1": {"azimuth_deg": 0}})[1] != k_best[1]
    # a tile far away from every source has no sources and ignores all edits
    fx, fy = lonlat_tile(*ll(84_000, 470_000), 15)
    assert eng.key(area, "best", 15, fx, fy, "01", None, 6, None)[2] == []


def test_http_revalidation(client):
    lon, lat = ll(85_000, 450_000)
    x, y = lonlat_tile(lon, lat, 14)
    url = f"/api/areas/sha256:area/tiles/best/14/{x}/{y}.png?mnc=01"
    r = client.get(url)
    etag = r.headers["etag"]
    assert "immutable" in r.headers["cache-control"]
    r2 = client.get(url, headers={"If-None-Match": etag})
    assert r2.status_code == 304 and r2.content == b""


def test_behaviour_map_layers(tmp_path):
    """A network-behaviour map job result (top-K raster + JSON) served as tiles and point queries."""
    orch = FakeOrch(tmp_path)
    k, step, x0, y1, w, h = 2, 100.0, 83_000.0, 451_000.0, 40, 20
    idx = np.zeros((k, h, w), np.float32)
    idx[1] = 2
    prob = np.stack([np.full((h, w), 0.7, np.float32), np.full((h, w), 0.2, np.float32)])
    other, none = np.full((h, w), 0.08, np.float32), np.full((h, w), 0.02, np.float32)
    tif = tmp_path / "serving-probability.tif"
    with rasterio.open(tif, "w", driver="GTiff", width=w, height=h, count=2 * k + 2, dtype="float32", crs=CRS,
                       transform=from_origin(x0, y1, step, step)) as ds:
        for i, b in enumerate([*idx, *prob, other, none], 1):
            ds.write(b, i)
    cells = [{"index": i, "key": key, "arfcn": 1500, "colour": "#112233"} for i, key in
             enumerate(["001-01-1", "001-01-2", "001-01-3"])]
    js = tmp_path / "serving-probability.json"
    js.write_text(json.dumps({"top_k": k, "cells": cells, "calibration": "literature-priors", "draws": [{}, {}]}))
    jobs = {"sha256:map": {"status": "done", "result": {"artefacts": [{"uri": tif.as_uri()}, {"uri": js.as_uri()}]}}}
    orch.job = lambda j: jobs[j] if j in jobs else (_ for _ in ()).throw(KeyError(j))
    orch.jobs = lambda type_, status="done", limit=200: [
        {"job_id": "sha256:map", "label": "ypenburg chat-only", "updated_at": "2026-12-25T00:00:00",
         "request": {"inputs": {"areas": [{"area_id": "sha256:area", "model": "fs"}], "mcc": "001", "mnc": "01",
                                "usage": {"name": "chat-only"}}}},
        {"job_id": "sha256:other", "label": None, "request": {"inputs": {"areas": [{"area_id": "sha256:x"}]}}}]
    c = TestClient(create_app(orch, overrides_dir=str(tmp_path / "ov")))
    listed = c.get("/api/behaviour", params={"area": "sha256:area"}).json()
    assert [(j["job_id"], j["label"], j["usage"]) for j in listed] == [("sha256:map", "ypenburg chat-only", "chat-only")]
    assert len(c.get("/api/behaviour").json()) == 2 and not c.get("/api/behaviour").json()[1]["named"]
    info = c.get("/api/behaviour/sha256:map").json()
    assert info["n_draws"] == 2 and info["calibration"] == "literature-priors" and "draws" not in info
    lon, lat = ll(84_000, 450_500)
    pt = c.get("/api/behaviour/sha256:map/point", params={"lon": lon, "lat": lat}).json()
    assert pt["inside"] and [r["key"] for r in pt["cells"]] == ["001-01-1", "001-01-3"] and pt["p_none"] == 0.02
    x, y = lonlat_tile(lon, lat, 13)
    for layer, q in (("pml", {}), ("pmax", {}), ("pnone", {}), ("pcell", {"cell": "001-01-3"})):
        r = c.get(f"/api/behaviour/sha256:map/tiles/{layer}/13/{x}/{y}.png", params=q)
        assert r.status_code == 200, r.text
        img = np.asarray(Image.open(io.BytesIO(r.content)))
        assert (img[..., 3] > 0).any()
        assert c.get(f"/api/behaviour/sha256:map/tiles/{layer}/13/{x}/{y}.png", params=q,
                     headers={"if-none-match": r.headers["etag"]}).status_code == 304
    assert c.get("/api/behaviour/sha256:nope").status_code == 404


def test_manual_served_and_help_links_resolve(tmp_path):
    import re
    from pathlib import Path

    static = Path(__file__).resolve().parents[1] / "static"
    html = (static / "manual.html").read_text()
    ids = set(re.findall(r'id="([^"]+)"', html))
    links = re.findall(r'href="/manual\.html#([^"]+)"', (static / "index.html").read_text())
    assert links and not [a for a in links if a not in ids], "rebuild: python tools/build_manual.py"
    c = TestClient(create_app(FakeOrch(tmp_path), overrides_dir=str(tmp_path / "ov")))
    r = c.get("/manual.html")
    assert r.status_code == 200 and "network-sims" in r.text
