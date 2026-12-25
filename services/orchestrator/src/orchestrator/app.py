"""REST API of the orchestrator.

Clients submit jobs for a given implementation; workers (runner sidecars) pull
them. Worker endpoints require a bearer token when ORCH_WORKER_TOKEN is set.
"""

from __future__ import annotations

import hmac
import logging
import os
import threading
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, Header, HTTPException, Query
from pydantic import BaseModel

from ns_contracts import (
    CONTRACT_VERSION,
    ClaimRequest,
    Completion,
    ComponentInfo,
    Heartbeat,
    JobRequest,
    JobState,
    Lease,
)

from . import __version__
from .areas import AreaRequest, HttpGeodata, plan_area
from .queue import Queue

log = logging.getLogger(__name__)


class Submission(BaseModel):
    implementation: str
    version: str
    request: JobRequest


def create_app(queue: Queue | None = None, sweep_seconds: float | None = None, geodata=None) -> FastAPI:
    token = os.environ.get("ORCH_WORKER_TOKEN") or None
    sweep_every = sweep_seconds if sweep_seconds is not None else float(os.environ.get("ORCH_SWEEP_SECONDS", "30"))
    stop = threading.Event()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        q = queue or Queue(
            os.environ["DATABASE_URL"],
            lease_seconds=int(os.environ.get("ORCH_LEASE_SECONDS", "600")),
            max_attempts=int(os.environ.get("ORCH_MAX_ATTEMPTS", "3")),
        )
        q.init_schema()
        app.state.queue = q

        def sweeper() -> None:
            while not stop.wait(sweep_every):
                try:
                    n = q.sweep()
                    if n:
                        log.warning("re-queued %d jobs with expired leases", n)
                except Exception:  # keep sweeping; database may come back
                    log.exception("sweep failed")

        t = threading.Thread(target=sweeper, name="lease-sweeper", daemon=True)
        if sweep_every > 0:
            t.start()
        yield
        stop.set()
        if queue is None:
            q.close()

    app = FastAPI(title="network-sims orchestrator", version=__version__, lifespan=lifespan)

    def q() -> Queue:
        return app.state.queue

    def worker_auth(authorization: str | None = Header(default=None)) -> None:
        if token is None:
            return
        expected = f"Bearer {token}"
        if authorization is None or not hmac.compare_digest(authorization, expected):
            raise HTTPException(401, "worker token required")

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "jobs": q().counts()}

    @app.get("/info", response_model=ComponentInfo)
    def info() -> ComponentInfo:
        return ComponentInfo(
            role="orchestrator", implementation="orchestrator", version=__version__,
            contract_version=CONTRACT_VERSION, job_types=[],
            capabilities={"queue": "postgresql", "worker_auth": token is not None},
        )

    # --- clients -------------------------------------------------------------

    @app.post("/queue/jobs", response_model=JobState, status_code=202)
    def submit(s: Submission) -> JobState:
        return q().submit(s.implementation, s.version, s.request)

    @app.get("/queue/jobs")
    def list_jobs(type: str | None = None, status: str | None = None, limit: int = Query(100, ge=1, le=1000),
                  with_request: bool = False) -> list[dict]:
        return q().jobs(type, status, limit, with_request)

    @app.get("/queue/jobs/{job_id}", response_model=JobState)
    def get(job_id: str) -> JobState:
        st = q().get(job_id)
        if st is None:
            raise HTTPException(404, "unknown job")
        return st

    @app.delete("/queue/jobs/{job_id}", response_model=JobState)
    def cancel(job_id: str) -> JobState:
        st = q().cancel(job_id)
        if st is None:
            raise HTTPException(404, "unknown job")
        return st

    # --- areas ---------------------------------------------------------------

    geo = geodata or HttpGeodata(os.environ.get("GEODATA_URL", "http://geodata:8000"))

    @app.post("/areas", status_code=202)
    def create_area(req: AreaRequest) -> dict:
        info_ = q().implementation(req.implementation, req.version)
        if info_ is None:
            raise HTTPException(422, f"implementation {req.implementation} {req.version or ''} not registered by any runner")
        try:
            plan = plan_area(req, info_, geo.select, geo.tool_versions())
        except (ValueError, NotImplementedError) as e:
            raise HTTPException(422, str(e))
        status = q().create_area(req, plan)
        return {**status, "plan": plan.summary()}

    @app.get("/areas")
    def list_areas() -> list[dict]:
        return q().areas()

    @app.get("/areas/{area_id}")
    def get_area(area_id: str) -> dict:
        st = q().area_status(area_id)
        if st is None:
            raise HTTPException(404, "unknown area")
        return st

    @app.get("/areas/{area_id}/manifest")
    def area_manifest(area_id: str) -> list[dict]:
        if q().area_status(area_id) is None:
            raise HTTPException(404, "unknown area")
        return q().area_manifest(area_id)

    @app.get("/registry")
    def registry() -> list[dict]:
        return q().implementations()

    # --- workers -------------------------------------------------------------

    @app.post("/registry", status_code=204, dependencies=[Depends(worker_auth)])
    def register(info_: ComponentInfo) -> None:
        q().register(info_)

    @app.post("/queue/claim", response_model=list[Lease], dependencies=[Depends(worker_auth)])
    def claim(req: ClaimRequest) -> list[Lease]:
        return q().claim(req)

    @app.post("/queue/{job_id}/heartbeat", status_code=204, dependencies=[Depends(worker_auth)])
    def heartbeat(job_id: str, hb: Heartbeat) -> None:
        if not q().heartbeat(job_id, hb):
            raise HTTPException(409, "lease lost")

    @app.post("/queue/{job_id}/complete", status_code=204, dependencies=[Depends(worker_auth)])
    def complete(job_id: str, done: Completion) -> None:
        try:
            ok = q().complete(job_id, done)
        except ValueError as e:
            raise HTTPException(422, str(e))
        if not ok:
            raise HTTPException(409, "lease lost")

    return app
