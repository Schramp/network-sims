import time

import pytest
from fastapi.testclient import TestClient

from conftest import CRS, HILL_X, HILL_Y
from geodata_service.app import create_app
from ns_contracts import Extent, Layer, TargetGrid, TerrainInput, ViewFormat
from ns_contracts.propagation import JobRequest


@pytest.fixture
def client(service):
    return TestClient(create_app(service))


def _request(catalogue):
    r = TerrainInput(layer=Layer.dtm, format=ViewFormat.esri_ascii,
                     target=TargetGrid(crs="EPSG:4326", resolution=0.0002, unit="deg")).recipe_for(
        catalogue.datasets[0].dataset, Extent.around(CRS, HILL_X, HILL_Y, 3_000))
    return r, JobRequest(type="terrain-view.v1", inputs={"recipe": r.model_dump(mode="json", exclude_none=True)})


def _wait(client, jid, timeout=60):
    t0 = time.time()
    while time.time() - t0 < timeout:
        s = client.get(f"/jobs/{jid}").json()
        if s["status"] in ("done", "failed"):
            return s
        time.sleep(0.1)
    raise TimeoutError


def test_info_and_datasets(client):
    info = client.get("/info").json()
    assert info["role"] == "geodata" and "terrain-view.v1" in info["job_types"]
    assert client.get("/datasets").json()[0]["id"] == "test-hill-dtm-5m"
    sel = client.get("/datasets/select", params={"layer": "dtm", "lon": 4.45, "lat": 52.05}).json()
    assert sel["analysis_crs"] == CRS
    assert client.get("/datasets/select", params={"layer": "dtm", "lon": 100, "lat": 0}).status_code == 404


def test_view_job_single_flight(client, service, catalogue, monkeypatch):
    import geodata_service.service as svc

    calls = []
    real = svc.build_view

    def counting(*a, **k):
        calls.append(1)
        time.sleep(0.3)
        return real(*a, **k)

    monkeypatch.setattr(svc, "build_view", counting)
    recipe, req = _request(catalogue)
    body = req.model_dump(mode="json")
    a = client.post("/jobs", json=body).json()
    same = client.post("/jobs", json={**body, "priority": "interactive"}).json()
    other = client.post("/jobs", json={**body, "options": {"note": "second caller"}}).json()
    assert a["job_id"] == same["job_id"] != other["job_id"]
    done = _wait(client, a["job_id"])
    assert done["status"] == "done", done
    assert _wait(client, other["job_id"])["status"] == "done"
    assert len(calls) == 1  # one build for one view id
    meta = client.get(f"/views/{recipe.view_id}").json()
    assert meta["artefact"]["id"] == done["result"]["artefacts"][0]["id"]
    data = client.get(f"/views/{recipe.view_id}/data")
    assert data.status_code == 200 and data.content.startswith(b"ncols")


def test_failed_job_reports_code(client, catalogue):
    recipe, req = _request(catalogue)
    bad = recipe.model_copy(update={"tool_versions": {"gdal": "0.0.1"}})
    body = JobRequest(type="terrain-view.v1", inputs={"recipe": bad.model_dump(mode="json")}).model_dump(mode="json")
    s = _wait(client, client.post("/jobs", json=body).json()["job_id"])
    assert s["status"] == "failed" and s["error"]["code"] == "unsupported_option"


def test_unknown_job_type(client):
    assert client.post("/jobs", json={"type": "nope", "inputs": {}}).status_code == 422
