import os
from datetime import datetime, timezone

import pytest

from ns_contracts import JobRequest, JobResult, Provenance
from orchestrator.queue import Queue

DSN = os.environ.get("DATABASE_URL")
def make_queue(**kw) -> Queue:
    if not DSN:
        pytest.skip("DATABASE_URL not set")
    q = Queue(DSN, **kw)
    q.init_schema()
    with q.pool.connection() as c:
        c.execute("TRUNCATE job, area_job, area, implementation")
    return q


@pytest.fixture
def queue():
    q = make_queue()
    yield q
    q.close()


def req(n: int = 0, priority: str = "batch", view: str | None = None, type_: str = "test.v1") -> JobRequest:
    inputs = {"n": n}
    if view:
        inputs["geodata"] = {"terrain": {"view_id": view}}
    return JobRequest(type=type_, inputs=inputs, priority=priority)


def result() -> JobResult:
    now = datetime.now(timezone.utc)
    return JobResult(artefacts=[], provenance=Provenance(
        role="test", implementation="impl", version="1", contract_version="0", started_at=now, finished_at=now))
