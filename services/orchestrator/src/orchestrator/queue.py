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
                """INSERT INTO job (job_id, type, implementation, version, request, view_ids, priority, status, label)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, 'queued', %s)
                   ON CONFLICT (job_id) DO UPDATE SET label = COALESCE(EXCLUDED.label, job.label)""",
                (jid, request.type, implementation, version, Jsonb(request.model_dump(mode="json")),
                 view_ids_in(request.inputs), PRIORITY[request.priority], request.label),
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

    def jobs(self, type_: str | None = None, status: str | None = None, limit: int = 100,
             with_request: bool = False) -> list[dict]:
        """Recent jobs, newest first (for pickers in the UI)."""
        cols = "job_id, type, implementation, version, label, status, progress, created_at, updated_at"
        if with_request:
            cols += ", request"
        where, args = [], []
        if type_:
            where.append("type = %s"); args.append(type_)
        if status:
            where.append("status = %s"); args.append(status)
        sql = f"SELECT {cols} FROM job {'WHERE ' + ' AND '.join(where) if where else ''} " \
              "ORDER BY updated_at DESC LIMIT %s"
        with self.pool.connection() as c:
            rows = c.execute(sql, (*args, limit)).fetchall()
        return [{**r, "created_at": r["created_at"].isoformat(), "updated_at": r["updated_at"].isoformat()}
                for r in rows]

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


# --- implementation registry and areas (methods added to Queue) ---------------------


def _register(self, info) -> None:
    with self.pool.connection() as c:
        c.execute(
            """INSERT INTO implementation (implementation, version, info, last_seen) VALUES (%s, %s, %s, now())
               ON CONFLICT (implementation, version) DO UPDATE SET info = EXCLUDED.info, last_seen = now()""",
            (info.implementation, info.version, Jsonb(info.model_dump(mode="json"))),
        )


def _implementation(self, implementation: str, version: str | None = None):
    from ns_contracts import ComponentInfo

    with self.pool.connection() as c:
        if version:
            row = c.execute("SELECT info FROM implementation WHERE implementation=%s AND version=%s",
                            (implementation, version)).fetchone()
        else:
            row = c.execute("SELECT info FROM implementation WHERE implementation=%s ORDER BY last_seen DESC LIMIT 1",
                            (implementation,)).fetchone()
    return ComponentInfo.model_validate(row["info"]) if row else None


def _implementations(self) -> list[dict]:
    with self.pool.connection() as c:
        return c.execute("SELECT implementation, version, last_seen FROM implementation ORDER BY last_seen DESC").fetchall()


def _create_area(self, request, plan) -> dict:
    """Store the area and queue its jobs (idempotent: same request -> same area and job ids)."""
    states = [self.submit(plan.implementation, plan.version, j.request) for j in plan.jobs]
    with self.pool.connection() as c:
        c.execute(
            "INSERT INTO area (area_id, name, request, plan) VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
            (plan.area_id, request.name, Jsonb(request.model_dump(mode="json")), Jsonb(plan.summary())),
        )
        with c.cursor() as cur:
            cur.executemany(
                """INSERT INTO area_job (area_id, job_id, source, cells) VALUES (%s, %s, %s, %s)
                   ON CONFLICT DO NOTHING""",
                [(plan.area_id, s.job_id, Jsonb(j.source), Jsonb([x.model_dump(mode="json") for x in j.cells]))
                 for s, j in zip(states, plan.jobs)],
            )
    return self.area_status(plan.area_id)


def _area_status(self, area_id: str) -> dict | None:
    with self.pool.connection() as c:
        a = c.execute("""SELECT area_id, name, plan, request - 'cells' - 'sites' AS params, created_at
                         FROM area WHERE area_id=%s""", (area_id,)).fetchone()
        if a is None:
            return None
        rows = c.execute(
            """SELECT j.status, count(*) AS n FROM area_job aj JOIN job j USING (job_id)
               WHERE aj.area_id=%s GROUP BY j.status""", (area_id,)).fetchall()
    return {**a, "jobs": {r["status"]: r["n"] for r in rows}}


def _areas(self) -> list[dict]:
    with self.pool.connection() as c:
        return c.execute(
            """SELECT a.area_id, a.name, a.plan, a.request - 'cells' - 'sites' AS params, a.created_at,
                      (SELECT jsonb_object_agg(status, n) FROM (
                         SELECT j.status, count(*) AS n FROM area_job aj JOIN job j USING (job_id)
                         WHERE aj.area_id = a.area_id GROUP BY j.status) s) AS jobs
               FROM area a ORDER BY a.created_at DESC""").fetchall()


def _area_manifest(self, area_id: str) -> list[dict]:
    with self.pool.connection() as c:
        return c.execute(
            """SELECT aj.job_id, aj.source, aj.cells, j.status, j.result, j.error
               FROM area_job aj JOIN job j USING (job_id) WHERE aj.area_id=%s ORDER BY aj.job_id""",
            (area_id,)).fetchall()


Queue.register = _register
Queue.implementation = _implementation
Queue.implementations = _implementations
Queue.create_area = _create_area
Queue.area_status = _area_status
Queue.areas = _areas
Queue.area_manifest = _area_manifest
