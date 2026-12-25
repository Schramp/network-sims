"""REST adapter: job types network-behaviour.map.v1 and network-behaviour.likelihood.v1.

Inputs name finished areas by id; the adapter reads their status and manifest from the
orchestrator (``ORCH_URL``) and the path loss rasters from the shared results volume
(``file://`` URIs). Area ids are content ids over their jobs, so the inputs pin every raster.
One job at a time, parallel over pixel chunks (``ADAPTER_WORKERS`` processes).
"""

from __future__ import annotations

import json
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import ValidationError

from ns_contracts import (
    CONTRACT_VERSION,
    ArtefactRef,
    ComponentInfo,
    ErrorCode,
    JobError,
    JobRequest,
    JobResult,
    JobState,
    JobStatus,
    Provenance,
    bytes_id,
    job_id,
)
from ns_contracts.artefacts import ArtefactKind
from ns_contracts.behaviour import LIKELIHOOD_JOB_TYPE, MAP_JOB_TYPE, BehaviourMapInputs, LikelihoodInputs

from . import __version__
from .compute import run_likelihood, run_map

IMPLEMENTATION = "nb-mc"
VERSION = __version__


def presets() -> dict:
    """Bundled literature profile and usage presets (GET /presets): starting points for job inputs."""
    root = resources.files("nb_mc") / "profiles"
    return {"profiles": {"literature-lte-v0": json.loads((root / "literature-lte-v0.json").read_text())},
            "usage": json.loads((root / "usage-presets.json").read_text())}


def info(workers: int) -> ComponentInfo:
    return ComponentInfo(
        role="network-behaviour", implementation=IMPLEMENTATION, version=VERSION, contract_version=CONTRACT_VERSION,
        job_types=[MAP_JOB_TYPE, LIKELIHOOD_JOB_TYPE],
        capabilities={"dynamics": ["static"], "records": "several per hypothesis (shared shadowing)",
                      "calibration": "literature-priors"},
        cpu_per_job=float(workers), memory_mb_per_job=4000,
    )


class Orchestrator:
    def __init__(self, url: str):
        self.client = httpx.Client(base_url=url, timeout=60)

    def area(self, area_id: str) -> tuple[dict, dict]:
        status = self.client.get(f"/areas/{area_id}").raise_for_status().json()
        manifest = self.client.get(f"/areas/{area_id}/manifest").raise_for_status().json()
        return status, manifest


def execute(request: JobRequest, orch, out_dir: str, workers: int) -> dict:
    parsed = (BehaviourMapInputs if request.type == MAP_JOB_TYPE else LikelihoodInputs).model_validate(request.inputs)
    areas = []
    for am in parsed.areas:
        status, manifest = orch.area(am.area_id)
        if set(status.get("jobs", {})) - {"done"}:
            raise ValueError(f"area {am.area_id} is not complete: {status.get('jobs')}")
        areas.append((status, manifest, am.model))
    if request.type == MAP_JOB_TYPE:
        return run_map(parsed, areas, out_dir, workers=workers)
    return run_likelihood(parsed, areas, out_dir, workers=workers)


def create_app(orch=None) -> FastAPI:
    out_root = Path(os.environ.get("ADAPTER_OUTPUT_DIR", "/out"))
    workers = int(os.environ.get("ADAPTER_WORKERS", str(os.cpu_count() or 1)))
    orch = orch or Orchestrator(os.environ.get("ORCH_URL", "http://orchestrator:8000"))
    pool = ThreadPoolExecutor(max_workers=1)
    jobs: dict[str, JobState] = {}
    lock = threading.Lock()
    app = FastAPI(title="network-sims nb-mc", version=VERSION)

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/info", response_model=ComponentInfo)
    def get_info() -> ComponentInfo:
        return info(workers)

    @app.get("/presets")
    def get_presets() -> dict:
        return presets()

    @app.post("/jobs", response_model=JobState, status_code=202)
    def submit(request: JobRequest) -> JobState:
        if request.type not in (MAP_JOB_TYPE, LIKELIHOOD_JOB_TYPE):
            raise HTTPException(422, f"unsupported job type {request.type}")
        inputs = {k: v for k, v in request.inputs.items() if k != "_resolved"}
        clean = request.model_copy(update={"inputs": inputs})
        try:
            (BehaviourMapInputs if request.type == MAP_JOB_TYPE else LikelihoodInputs).model_validate(inputs)
        except ValidationError as e:
            raise HTTPException(422, str(e))
        jid = job_id(clean, IMPLEMENTATION, VERSION)
        with lock:
            if jid in jobs and jobs[jid].status in (JobStatus.queued, JobStatus.running, JobStatus.done):
                return jobs[jid]
            jobs[jid] = JobState(job_id=jid, status=JobStatus.running)
        started = datetime.now(timezone.utc)
        out_dir = out_root / jid.split(":", 1)[1]
        fut = pool.submit(execute, clean, orch, str(out_dir), workers)

        def done(f) -> None:
            err = f.exception()
            if err is None:
                r = f.result()
                arts = []
                for path, media, kind in r["files"]:
                    p = Path(path)
                    arts.append(ArtefactRef(id=bytes_id(p.read_bytes()), uri=p.as_uri(), bytes=p.stat().st_size,
                                            media_type=media, kind=ArtefactKind(kind)))
                prov = Provenance(
                    role="network-behaviour", implementation=IMPLEMENTATION, version=VERSION,
                    contract_version=CONTRACT_VERSION, parameters={"summary": r["summary"]},
                    input_ids=sorted(a["area_id"] for a in inputs["areas"]), output_ids=[a.id for a in arts],
                    started_at=started, finished_at=datetime.now(timezone.utc))
                state = JobState(job_id=jid, status=JobStatus.done, progress=1.0,
                                 result=JobResult(artefacts=arts, provenance=prov))
            else:
                code = ErrorCode.invalid_input if isinstance(err, (ValueError, NotImplementedError, KeyError)) \
                    else ErrorCode.internal
                state = JobState(job_id=jid, status=JobStatus.failed, error=JobError(
                    code=code, message=f"{type(err).__name__}: {err}", retryable=code is ErrorCode.internal))
            with lock:
                jobs[jid] = state

        fut.add_done_callback(done)
        return jobs[jid]

    @app.get("/jobs/{job_id}", response_model=JobState)
    def get_job(job_id: str) -> JobState:
        if job_id not in jobs:
            raise HTTPException(404, "unknown job")
        return jobs[job_id]

    return app
