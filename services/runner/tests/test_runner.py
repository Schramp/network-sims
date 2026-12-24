import hashlib
import json
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from ns_contracts import (
    CONTRACT_VERSION, ComponentInfo, Extent, JobRequest, Layer, Lease, TargetGrid, TerrainInput,
    TerrainDataset, TerrainViewRef, ViewFormat,
)
from ns_store import LocalStore
from runner.main import Runner, find_view_refs

NOW = datetime.now(timezone.utc)
DATASET = TerrainDataset(id="test-dtm", layer="dtm", crs="EPSG:32631", crs_kind="projected",
                         vertical_datum="EPSG:5773", resolution=5, unit="m",
                         coverage={"lon_min": 0, "lat_min": 50, "lon_max": 6, "lat_max": 54}, licence="synthetic")
RECIPE = TerrainInput(layer=Layer.dtm, format=ViewFormat.npy,
                      target=TargetGrid(crs="EPSG:4326", resolution=0.0001, unit="deg")).recipe_for(
    DATASET, Extent.around("EPSG:32631", 600_000, 5_770_000, 1_000))
VIEW = TerrainViewRef.for_recipe(RECIPE)
VIEW_BYTES = b"fake-npy-bytes"
INFO = ComponentInfo(role="propagation", implementation="fake", version="1", contract_version=CONTRACT_VERSION,
                     job_types=["propagation.v1"])


def lease(inputs):
    return Lease(job_id="sha256:" + "a" * 64, lease_id="00000000-0000-0000-0000-000000000001",
                 expires_at=NOW + timedelta(minutes=10), attempt=1,
                 request=JobRequest(type="propagation.v1", inputs=inputs))


class World:
    """Fake orchestrator, geodata service and adapter."""

    def __init__(self, tmp_path, geodata_fails=False):
        self.out = tmp_path / "out"
        self.out.mkdir()
        self.completions, self.adapter_bodies = [], []
        self.geodata_fails = geodata_fails

    def orch(self, request: httpx.Request):
        if request.url.path.endswith("/complete"):
            self.completions.append(json.loads(request.content))
            return httpx.Response(204)
        return httpx.Response(204)

    def geodata(self, request: httpx.Request):
        p = request.url.path
        if p == "/jobs":
            if self.geodata_fails:
                return httpx.Response(202, json={"job_id": "sha256:" + "b" * 64, "status": "failed",
                                                 "error": {"code": "out_of_area", "message": "no data"}})
            return httpx.Response(202, json={"job_id": "sha256:" + "b" * 64, "status": "done"})
        if p == f"/views/{VIEW.view_id}":
            return httpx.Response(200, json={"view_id": VIEW.view_id, "artefact": {
                "id": "sha256:" + hashlib.sha256(VIEW_BYTES).hexdigest(), "uri": "file:///store/views/x.npy",
                "media_type": "application/x-npy", "kind": "terrain_view"}, "grid": {}})
        if p == f"/views/{VIEW.view_id}/data":
            return httpx.Response(200, content=VIEW_BYTES)
        return httpx.Response(404)

    def adapter(self, request: httpx.Request):
        if request.url.path == "/info":
            return httpx.Response(200, json=INFO.model_dump(mode="json"))
        if request.url.path == "/jobs":
            body = json.loads(request.content)
            self.adapter_bodies.append(body)
            f = self.out / "path_loss.tif"
            f.write_bytes(b"raster")
            return httpx.Response(202, json={"job_id": "sha256:" + "c" * 64, "status": "done", "result": {
                "artefacts": [{"id": "sha256:" + hashlib.sha256(b"raster").hexdigest(), "uri": f.as_uri(),
                               "media_type": "image/tiff", "kind": "raster"}],
                "provenance": {"role": "propagation", "implementation": "fake", "version": "1",
                               "contract_version": CONTRACT_VERSION, "started_at": NOW.isoformat(),
                               "finished_at": NOW.isoformat()}}})
        return httpx.Response(404)

    def runner(self, tmp_path):
        c = lambda h, base: httpx.Client(transport=httpx.MockTransport(h), base_url=base)
        return Runner(c(self.orch, "http://orch"), c(self.adapter, "http://adapter"), c(self.geodata, "http://geo"),
                      cache_dir=tmp_path / "cache", results=LocalStore(tmp_path / "results"), worker_id="w",
                      slots=1, heartbeat_seconds=60)


def test_find_view_refs():
    refs = find_view_refs({"geodata": {"terrain": VIEW.model_dump(mode="json")}, "x": [1, {"y": 2}]})
    assert [r.view_id for r in refs] == [VIEW.view_id]


def test_job_runs_with_resolved_view_and_uploads_result(tmp_path):
    w = World(tmp_path)
    r = w.runner(tmp_path)
    r.handle(lease({"geodata": {"terrain": VIEW.model_dump(mode="json")}}))
    (done,) = w.completions
    assert done["outcome"] == "done"
    art = done["result"]["artefacts"][0]
    assert art["uri"].startswith("file://") and "/results/results/" in art["uri"]
    resolved = w.adapter_bodies[0]["inputs"]["_resolved"]["views"][VIEW.view_id]
    assert open(resolved["path"], "rb").read() == VIEW_BYTES
    assert r.cache.view_ids() == [VIEW.view_id]
    # second job: view comes from the node cache, no new download
    w.geodata = lambda req: httpx.Response(500)
    r.cache.geodata = httpx.Client(transport=httpx.MockTransport(w.geodata), base_url="http://geo")
    r.handle(lease({"geodata": {"terrain": VIEW.model_dump(mode="json")}}))
    assert w.completions[1]["outcome"] == "done"


def test_unavailable_view_reports_retryable_input_error(tmp_path):
    w = World(tmp_path, geodata_fails=True)
    w.runner(tmp_path).handle(lease({"geodata": {"terrain": VIEW.model_dump(mode="json")}}))
    (failed,) = w.completions
    assert failed["outcome"] == "failed"
    assert failed["error"]["code"] == "input_unavailable" and failed["error"]["retryable"]


def test_points_table_resolved_from_store_and_hash_checked(tmp_path):
    from runner.main import find_table_refs
    w = World(tmp_path)
    r = w.runner(tmp_path)
    data = b"id,lon,lat\np1,4.35,52.04\n"
    src = tmp_path / "pts.csv"
    src.write_bytes(data)
    r.results.put("inputs/pts.csv", src)
    ref = {"id": "sha256:" + hashlib.sha256(data).hexdigest(), "uri": r.results.uri("inputs/pts.csv"),
           "media_type": "text/csv", "kind": "table"}
    inputs = {"geodata": {"terrain": VIEW.model_dump(mode="json")}, "target": {"mode": "points", "points": ref}}
    assert [t.id for t in find_table_refs(inputs)] == [ref["id"]]
    r.handle(lease(inputs))
    assert w.completions[-1]["outcome"] == "done"
    resolved = w.adapter_bodies[-1]["inputs"]["_resolved"]["artefacts"][ref["id"]]
    assert open(resolved["path"], "rb").read() == data
    bad = {**ref, "id": "sha256:" + "0" * 64}
    r.handle(lease({"target": {"mode": "points", "points": bad}}))
    assert w.completions[-1]["error"]["code"] == "input_unavailable"
