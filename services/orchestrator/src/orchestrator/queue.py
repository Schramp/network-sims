"""PostgreSQL work queue: submit, claim (FOR UPDATE SKIP LOCKED), heartbeat, complete, sweep.

Jobs are content-addressed (job id = hash of request + implementation + version),
so submitting an existing job returns it instead of queueing a duplicate: the
queue doubles as the result cache.
"""

from __future__ import annotations

from importlib import resources
from typing import Any

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from ns_contracts import (
    ClaimRequest,
    Completion,
    ErrorCode,
    Heartbeat,
    JobError,
    JobRequest,
    JobState,
    JobStatus,
    Lease,
    Priority,
    job_id,
)

PRIORITY = {Priority.interactive: 0, Priority.batch: 1}


def view_ids_in(obj: Any) -> list[str]:
    """All terrain view ids referenced anywhere in a request's inputs."""
    found: set[str] = set()

    def walk(o: Any) -> None:
        if isinstance(o, dict):
            v = o.get("view_id")
            if isinstance(v, str):
                found.add(v)
            for x in o.values():
                walk(x)
        elif isinstance(o, list):
            for x in o:
                walk(x)

    walk(obj)
    return sorted(found)


def _state(row: dict) -> JobState:
    return JobState(
        job_id=row["job_id"], status=JobStatus(row["status"]), progress=row["progress"],
        result=row["result"], error=row["error"],
    )


class Queue:
    def __init__(self, dsn: str, lease_seconds: int = 600, max_attempts: int = 3, pool_size: int = 10):
        self.lease_seconds = lease_seconds
        self.max_attempts = max_attempts
        self.pool = ConnectionPool(dsn, min_size=1, max_size=pool_size, kwargs={"row_factory": dict_row}, open=True)

    def close(self) -> None:
        self.pool.close()

    def init_schema(self) -> None:
        sql = resources.files("orchestrator").joinpath("schema.sql").read_text()
        with self.pool.connection() as c:
            c.execute("SELECT pg_advisory_lock(424242)")  # one migrator at a time
            try:
                c.execute(sql)
            finally:
                c.execute("SELECT pg_advisory_unlock(424242)")

    # --- submit / read -------------------------------------------------------

    def submit(self, implementation: str, version: str, request: JobRequest) -> JobState:
        jid = job_id(request, implementation, version)
        with self.pool.connection() as c:
            c.execute(
                """INSERT INTO job (job_id, type, implementation, version, request, view_ids, priority, status)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, 'queued')
                   ON CONFLICT (job_id) DO NOTHING""",
                (jid, request.type, implementation, version, Jsonb(request.model_dump(mode="json")),
                 view_ids_in(request.inputs), PRIORITY[request.priority]),
            )
            # Resubmitting a failed or cancelled job queues it again; a higher priority is kept.
            row = c.execute(
                """UPDATE job SET
                     status = CASE WHEN status IN ('failed','cancelled') THEN 'queued' ELSE status END,
                     attempt = CASE WHEN status IN ('failed','cancelled') THEN 0 ELSE attempt END,
                     error = CASE WHEN status IN ('failed','cancelled') THEN NULL ELSE error END,
                     priority = LEAST(priority, %s), updated_at = now()
                   WHERE job_id = %s RETURNING *""",
                (PRIORITY[request.priority], jid),
            ).fetchone()
        return _state(row)

    def get(self, jid: str) -> JobState | None:
        with self.pool.connection() as c:
            row = c.execute("SELECT * FROM job WHERE job_id = %s", (jid,)).fetchone()
        return _state(row) if row else None

    def cancel(self, jid: str) -> JobState | None:
        with self.pool.connection() as c:
            row = c.execute(
                """UPDATE job SET status='cancelled', lease_id=NULL, lease_expires=NULL, updated_at=now()
                   WHERE job_id=%s AND status IN ('queued','running') RETURNING *""", (jid,),
            ).fetchone()
        return _state(row) if row else self.get(jid)

    def counts(self) -> dict[str, int]:
        with self.pool.connection() as c:
            rows = c.execute("SELECT status, count(*) AS n FROM job GROUP BY status").fetchall()
        return {r["status"]: r["n"] for r in rows}

    # --- worker side ---------------------------------------------------------

    def claim(self, req: ClaimRequest) -> list[Lease]:
        with self.pool.connection() as c:
            rows = c.execute(
                """UPDATE job SET status='running', attempt=attempt+1, lease_id=gen_random_uuid(),
                          lease_expires=now() + make_interval(secs => %s), worker_id=%s, progress=0, updated_at=now()
                   WHERE job_id IN (
                     SELECT job_id FROM job
                     WHERE status='queued' AND type = ANY(%s) AND implementation=%s AND version=%s
                     ORDER BY priority, (view_ids && %s::text[]) DESC, created_at
                     LIMIT %s FOR UPDATE SKIP LOCKED)
                   RETURNING job_id, lease_id, lease_expires, attempt, request""",
                (self.lease_seconds, req.worker_id, req.job_types, req.implementation, req.version,
                 req.view_ids_cached, req.max_jobs),
            ).fetchall()
        return [
            Lease(job_id=r["job_id"], lease_id=str(r["lease_id"]), expires_at=r["lease_expires"],
                  attempt=r["attempt"], request=JobRequest.model_validate(r["request"]))
            for r in rows
        ]

    def heartbeat(self, jid: str, hb: Heartbeat) -> bool:
        """Extend the lease. False if the lease is no longer held (expired and re-queued, cancelled)."""
        with self.pool.connection() as c:
            row = c.execute(
                """UPDATE job SET lease_expires = now() + make_interval(secs => %s), progress=%s, updated_at=now()
                   WHERE job_id=%s AND status='running' AND lease_id=%s::uuid RETURNING job_id""",
                (self.lease_seconds, hb.progress, jid, hb.lease_id),
            ).fetchone()
        return row is not None

    def complete(self, jid: str, done: Completion) -> bool:
        """Record the outcome. False if the lease is no longer held.

        A retryable failure is queued again while attempts remain.
        """
        with self.pool.connection() as c:
            cur = c.execute(
                "SELECT attempt FROM job WHERE job_id=%s AND status='running' AND lease_id=%s::uuid FOR UPDATE",
                (jid, done.lease_id),
            ).fetchone()
            if cur is None:
                return False
            if done.outcome == "done":
                if done.result is None:
                    raise ValueError("outcome 'done' needs a result")
                c.execute(
                    """UPDATE job SET status='done', progress=1, result=%s, error=NULL,
                              lease_id=NULL, lease_expires=NULL, updated_at=now() WHERE job_id=%s""",
                    (Jsonb(done.result.model_dump(mode="json")), jid),
                )
                return True
            error = done.error or JobError(code=ErrorCode.internal, message="failed without error detail")
            retry = error.retryable and cur["attempt"] < self.max_attempts
            c.execute(
                """UPDATE job SET status=%s, error=%s, lease_id=NULL, lease_expires=NULL, worker_id=NULL,
                          updated_at=now() WHERE job_id=%s""",
                ("queued" if retry else "failed", Jsonb(error.model_dump(mode="json")), jid),
            )
        return True

    def sweep(self) -> int:
        """Return jobs with expired leases to the queue (or fail them after max_attempts)."""
        err = JobError(code=ErrorCode.internal, message="lease expired too often (worker lost?)", retryable=True)
        with self.pool.connection() as c:
            rows = c.execute(
                """UPDATE job SET
                     status = CASE WHEN attempt >= %s THEN 'failed' ELSE 'queued' END,
                     error  = CASE WHEN attempt >= %s THEN %s ELSE error END,
                     lease_id=NULL, lease_expires=NULL, worker_id=NULL, updated_at=now()
                   WHERE status='running' AND lease_expires < now() RETURNING job_id""",
                (self.max_attempts, self.max_attempts, Jsonb(err.model_dump(mode="json"))),
            ).fetchall()
        return len(rows)
