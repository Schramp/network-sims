import time

from fastapi.testclient import TestClient

from ns_contracts import CellId
from ns_contracts.behaviour import LIKELIHOOD_JOB_TYPE, Evidence, EvidenceRecord, Hypothesis, PointLocation, Sampling
from nb_mc.app import create_app

from test_compute import ll


class FakeOrch:
    def __init__(self, area):
        self.a = area

    def area(self, area_id):
        if area_id != "sha256:area":
            raise KeyError(area_id)
        return self.a


def test_likelihood_job_roundtrip(area, profile, usage, tmp_path, monkeypatch):
    monkeypatch.setenv("ADAPTER_OUTPUT_DIR", str(tmp_path))
    monkeypatch.setenv("ADAPTER_WORKERS", "1")
    client = TestClient(create_app(FakeOrch(area)))
    info = client.get("/info").json()
    assert info["role"] == "network-behaviour" and LIKELIHOOD_JOB_TYPE in info["job_types"]
    assert "literature-lte-v0" in client.get("/presets").json()["profiles"]
    inputs = {"areas": [{"area_id": "sha256:area", "model": "fs"}], "profile": profile.model_dump(mode="json"),
              "usage": usage.model_dump(mode="json"),
              "evidence": Evidence(records=[EvidenceRecord(cell=CellId(mcc="001", mnc="01", technology="lte", eci=2))])
              .model_dump(mode="json"),
              "hypotheses": [Hypothesis(id=h, location=PointLocation(position=ll(x, 450_000), sigma_m=50))
                             .model_dump(mode="json") for h, x in (("w", 83_500), ("e", 85_000))],
              "sampling": Sampling(outer_draws=2, inner_draws=2, chain_steps=20, burn_in=5, snapshots=2,
                                   connected_steps=10).model_dump(mode="json")}
    r = client.post("/jobs", json={"type": LIKELIHOOD_JOB_TYPE, "inputs": inputs})
    assert r.status_code == 202, r.text
    jid = r.json()["job_id"]
    for _ in range(200):
        state = client.get(f"/jobs/{jid}").json()
        if state["status"] != "running":
            break
        time.sleep(0.05)
    assert state["status"] == "done", state
    assert state["result"]["artefacts"][0]["media_type"] == "application/json"
    bad = client.post("/jobs", json={"type": LIKELIHOOD_JOB_TYPE, "inputs": {**inputs, "hypotheses": []}})
    assert bad.status_code == 422
