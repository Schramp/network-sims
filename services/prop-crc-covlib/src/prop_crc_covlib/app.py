"""REST API: common component endpoints, job type propagation.v1.

The runner sidecar adds ``inputs["_resolved"]["views"][view_id] = {"path", "meta"}``
with local paths of the terrain views before calling ``POST /jobs``; that key is
not part of the contract and is ignored when computing job ids.
"""

from __future__ import annotations

import multiprocessing
import os
import threading
from concurrent.futures import ProcessPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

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
    Layer,
    PointsTarget,
    PropagationInputs,
    Provenance,
    TargetGrid,
    TerrainInput,
    ViewFormat,
    bytes_id,
    job_id,
)
from ns_contracts.artefacts import ArtefactKind
from ns_contracts.propagation import JOB_TYPE

from . import CRC_COVLIB_COMMIT, __version__
from .compute import MODELS, SURFACE_MODELS, run

IMPLEMENTATION = "crc-covlib"
VERSION = f"{__version__}+crc-covlib.{CRC_COVLIB_COMMIT[:8]}"
SURFACE = TerrainInput(
    role="surface", layer=Layer.dsm, format=ViewFormat.npy,
    target=TargetGrid(crs="EPSG:4326", resolution=0.00005, unit="deg"),
    only_for_options={"model": list(SURFACE_MODELS)},
)
TERRAIN = TerrainInput(
    layer=Layer.dtm, format=ViewFormat.npy,
    target=TargetGrid(crs="EPSG:4326", resolution=0.00005, unit="deg"),
)
OPTIONS_SCHEMA = {
    "type": "object",
    "properties": {
        "model": {"enum": list(MODELS), "default": "LONGLEY_RICE"},
        "terrain_sampling_m": {"type": "number", "exclusiveMinimum": 0},
        "time_percent": {"type": "number", "minimum": 1, "maximum": 50, "default": 50},
        "location_percent": {"type": "number", "exclusiveMinimum": 0, "exclusiveMaximum": 100, "default": 50},
        # Experimental: TX pattern inside crc-covlib; the result is then transmission loss (path loss minus TX gain).
        "tx_antenna": {
            "type": "object",
            "properties": {
                "azimuth_deg": {"type": "number"}, "tilt_deg": {"type": "number"},
                "max_gain_dbi": {"type": "number"}, "phi3db_deg": {"type": "number", "exclusiveMinimum": 0},
                "theta3db_deg": {"type": "number", "exclusiveMinimum": 0}, "a_max_db": {"type": "number"},
                "sla_v_db": {"type": "number"},
                "approximation": {"enum": ["H_PATTERN_ONLY", "V_PATTERN_ONLY", "SUMMING", "WEIGHTED_SUMMING", "HYBRID"]},
            },
            "required": ["azimuth_deg", "phi3db_deg", "theta3db_deg"],
            "additionalProperties": False,
        },
    },
    "additionalProperties": False,
}


def info() -> ComponentInfo:
    return ComponentInfo(
        role="propagation", implementation=IMPLEMENTATION, version=VERSION, contract_version=CONTRACT_VERSION,
        job_types=[JOB_TYPE], options_schema=OPTIONS_SCHEMA, terrain_inputs=[TERRAIN, SURFACE],
        capabilities={"quantity": "path_loss_db", "modes": ["grid", "points"], "terrain": True, "surface": list(SURFACE_MODELS), "clutter": False},
        needs_pattern=False, cpu_per_job=1.0, memory_mb_per_job=1500,
    )


def create_app() -> FastAPI:
    out_root = Path(os.environ.get("ADAPTER_OUTPUT_DIR", "/out"))
    workers = int(os.environ.get("ADAPTER_WORKERS", str(os.cpu_count() or 1)))
    pool = ProcessPoolExecutor(max_workers=workers, mp_context=multiprocessing.get_context("spawn"))
    jobs: dict[str, JobState] = {}
    lock = threading.Lock()
    app = FastAPI(title="network-sims prop-crc-covlib", version=VERSION)

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/info", response_model=ComponentInfo)
    def get_info() -> ComponentInfo:
        return info()

    @app.post("/jobs", response_model=JobState, status_code=202)
    def submit(request: JobRequest) -> JobState:
        if request.type != JOB_TYPE:
            raise HTTPException(422, f"unsupported job type {request.type}")
        inputs = dict(request.inputs)
        resolved = inputs.pop("_resolved", {})
        clean = request.model_copy(update={"inputs": inputs})
        try:
            parsed = PropagationInputs.model_validate(inputs)
            unknown = set(request.options) - set(OPTIONS_SCHEMA["properties"])
            if unknown:
                raise ValueError(f"unknown options {sorted(unknown)}")
        except (ValidationError, ValueError) as e:
            raise HTTPException(422, str(e))
        views = resolved.get("views", {})
        if request.options.get("model", "LONGLEY_RICE") != "FREE_SPACE" and parsed.geodata.terrain.view_id not in views:
            raise HTTPException(422, "terrain view not resolved to a local path (runner adds inputs._resolved)")
        if request.options.get("model") in SURFACE_MODELS and (
                parsed.geodata.surface is None or parsed.geodata.surface.view_id not in views):
            raise HTTPException(422, f"model {request.options['model']} needs a resolved surface (DSM) view")
        if isinstance(parsed.target, PointsTarget) and parsed.target.points.id not in resolved.get("artefacts", {}):
            raise HTTPException(422, "points table not resolved to a local path (runner adds inputs._resolved)")
        jid = job_id(clean, IMPLEMENTATION, VERSION)
        with lock:
            if jid in jobs and jobs[jid].status in (JobStatus.queued, JobStatus.running, JobStatus.done):
                return jobs[jid]
            jobs[jid] = JobState(job_id=jid, status=JobStatus.running)
        started = datetime.now(timezone.utc)
        out_dir = out_root / jid.split(":", 1)[1]
        fut = pool.submit(run, inputs, resolved, dict(request.options), str(out_dir))

        def done(f) -> None:
            err = f.exception()
            if err is None:
                r = f.result()
                path = Path(r["path"])
                art = ArtefactRef(id=bytes_id(path.read_bytes()), uri=path.as_uri(), bytes=path.stat().st_size,
                                  media_type=r["media_type"], kind=ArtefactKind(r["kind"]))
                prov = Provenance(
                    role="propagation", implementation=IMPLEMENTATION, version=VERSION,
                    contract_version=CONTRACT_VERSION, parameters={**request.options, "summary": r["summary"]},
                    input_ids=sorted(views) + sorted(resolved.get("artefacts", {})), output_ids=[art.id], started_at=started,
                    finished_at=datetime.now(timezone.utc),
                )
                state = JobState(job_id=jid, status=JobStatus.done, progress=1.0,
                                 result=JobResult(artefacts=[art], provenance=prov))
            else:
                code = ErrorCode.invalid_input if isinstance(err, (ValueError, NotImplementedError)) else ErrorCode.internal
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
