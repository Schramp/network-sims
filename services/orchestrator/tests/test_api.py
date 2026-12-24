import pytest
from fastapi.testclient import TestClient

from conftest import req, result
from orchestrator.app import create_app


@pytest.fixture
def client(queue, monkeypatch):
    monkeypatch.setenv("ORCH_WORKER_TOKEN", "test-token")
    with TestClient(create_app(queue, sweep_seconds=0)) as c:
        yield c


AUTH = {"Authorization": "Bearer test-token"}


def test_full_cycle(client):
    sub = {"implementation": "impl", "version": "1", "request": req(7).model_dump(mode="json")}
    st = client.post("/queue/jobs", json=sub).json()
    assert st["status"] == "queued"
    claim = {"worker_id": "w1", "job_types": ["test.v1"], "implementation": "impl", "version": "1"}
    assert client.post("/queue/claim", json=claim).status_code == 401
    leases = client.post("/queue/claim", json=claim, headers=AUTH).json()
    assert len(leases) == 1 and leases[0]["request"]["inputs"] == {"n": 7}
    jid, lid = leases[0]["job_id"], leases[0]["lease_id"]
    assert client.post(f"/queue/{jid}/heartbeat", json={"lease_id": lid, "progress": 0.3}, headers=AUTH).status_code == 204
    done = {"lease_id": lid, "outcome": "done", "result": result().model_dump(mode="json")}
    assert client.post(f"/queue/{jid}/complete", json=done, headers=AUTH).status_code == 204
    assert client.post(f"/queue/{jid}/complete", json=done, headers=AUTH).status_code == 409
    assert client.get(f"/queue/jobs/{jid}").json()["status"] == "done"
    assert client.get("/health").json()["jobs"] == {"done": 1}


def test_unknown_job(client):
    assert client.get("/queue/jobs/sha256:" + "0" * 64).status_code == 404
