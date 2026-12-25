import threading
import time

import pytest

from conftest import make_queue, req, result
from ns_contracts import ClaimRequest, Completion, Heartbeat, JobError
from orchestrator.queue import view_ids_in

V1, V2 = "sha256:" + "1" * 64, "sha256:" + "2" * 64


def claim(q, n=1, impl="impl", version="1", types=("test.v1",), cached=()):
    return q.claim(ClaimRequest(worker_id="w", job_types=list(types), implementation=impl, version=version,
                                max_jobs=n, view_ids_cached=list(cached)))


def test_view_ids_found_anywhere():
    assert view_ids_in({"a": [{"view_id": V1}], "b": {"c": {"view_id": V2}}}) == [V1, V2]


def test_submit_is_idempotent_and_keeps_higher_priority(queue):
    a = queue.submit("impl", "1", req(1))
    b = queue.submit("impl", "1", req(1, priority="interactive"))
    assert a.job_id == b.job_id and b.status == "queued"
    assert queue.counts() == {"queued": 1}
    assert queue.submit("impl", "2", req(1)).job_id != a.job_id  # other version, other job


def test_claim_matches_implementation_and_orders_by_priority(queue):
    queue.submit("other", "1", req(0))
    slow = queue.submit("impl", "1", req(1))
    fast = queue.submit("impl", "1", req(2, priority="interactive"))
    leases = claim(queue, n=5)
    assert [l.job_id for l in leases] == [fast.job_id, slow.job_id]
    assert claim(queue) == []


def test_claim_prefers_cached_views(queue):
    a = queue.submit("impl", "1", req(1, view=V1))
    b = queue.submit("impl", "1", req(2, view=V2))
    assert claim(queue, cached=[V2])[0].job_id == b.job_id
    assert claim(queue)[0].job_id == a.job_id


def test_concurrent_claims_never_double_assign(queue):
    ids = {queue.submit("impl", "1", req(i)).job_id for i in range(60)}
    got, lock = [], threading.Lock()

    def worker():
        while True:
            leases = claim(queue, n=3)
            if not leases:
                return
            with lock:
                got.extend(l.job_id for l in leases)

    threads = [threading.Thread(target=worker) for _ in range(8)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert sorted(got) == sorted(ids)


def test_heartbeat_and_complete_need_the_lease(queue):
    jid = queue.submit("impl", "1", req(1)).job_id
    lease = claim(queue)[0]
    assert not queue.heartbeat(jid, Heartbeat(lease_id="00000000-0000-0000-0000-000000000000"))
    assert queue.heartbeat(jid, Heartbeat(lease_id=lease.lease_id, progress=0.5))
    assert queue.get(jid).progress == 0.5
    assert queue.complete(jid, Completion(lease_id=lease.lease_id, outcome="done", result=result()))
    st = queue.get(jid)
    assert st.status == "done" and st.result is not None
    assert not queue.complete(jid, Completion(lease_id=lease.lease_id, outcome="done", result=result()))
    # resubmitting a done job returns the cached result
    assert queue.submit("impl", "1", req(1)).status == "done"


def test_retryable_failure_requeues_until_max_attempts(queue):
    jid = queue.submit("impl", "1", req(1)).job_id
    err = JobError(code="internal", message="boom", retryable=True)
    for attempt in (1, 2, 3):
        lease = claim(queue)[0]
        assert lease.attempt == attempt
        queue.complete(jid, Completion(lease_id=lease.lease_id, outcome="failed", error=err))
    st = queue.get(jid)
    assert st.status == "failed" and st.error.message == "boom"
    assert queue.submit("impl", "1", req(1)).status == "queued"  # explicit resubmit retries


def test_non_retryable_failure_fails_at_once(queue):
    jid = queue.submit("impl", "1", req(1)).job_id
    lease = claim(queue)[0]
    queue.complete(jid, Completion(lease_id=lease.lease_id, outcome="failed",
                                   error=JobError(code="invalid_input", message="bad")))
    assert queue.get(jid).status == "failed"


def test_sweep_requeues_expired_leases():
    q = make_queue(lease_seconds=1, max_attempts=2)
    try:
        jid = q.submit("impl", "1", req(1)).job_id
        first = claim(q)[0]
        time.sleep(1.3)
        assert q.sweep() == 1 and q.get(jid).status == "queued"
        assert not q.heartbeat(jid, Heartbeat(lease_id=first.lease_id))  # old worker lost its lease
        claim(q)
        time.sleep(1.3)
        assert q.sweep() == 1
        st = q.get(jid)
        assert st.status == "failed" and "lease expired" in st.error.message
    finally:
        q.close()


def test_cancel(queue):
    jid = queue.submit("impl", "1", req(1)).job_id
    assert queue.cancel(jid).status == "cancelled"
    assert claim(queue) == []


def test_label_not_in_job_id_and_listing(queue):
    a = queue.submit("impl", "1", req(7).model_copy(update={"label": "first name"}))
    b = queue.submit("impl", "1", req(7).model_copy(update={"label": "second name"}))
    assert a.job_id == b.job_id
    queue.submit("impl", "1", req(7))  # no label: keeps the last one
    queue.submit("impl", "1", req(8, type_="other.v1"))
    rows = queue.jobs(type_="test.v1", with_request=True)
    assert [r["label"] for r in rows] == ["second name"] and rows[0]["request"]["inputs"] == {"n": 7}
    assert len(queue.jobs()) == 2 and queue.jobs(status="done") == []
