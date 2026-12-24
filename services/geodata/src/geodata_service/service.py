"""Service logic: catalogue queries and terrain-view jobs (single-flight per view id)."""

from __future__ import annotations

import logging
import os
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from datetime import datetime, timezone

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
    Position,
    Provenance,
    TerrainDataset,
    TerrainViewRecipe,
    analysis_crs,
    job_id,
)
from ns_contracts.geodata import select_dataset

from . import __version__
from .config import Catalogue
from ns_store import Store
from .views import ViewError, build_view, load_view_meta, tool_versions

log = logging.getLogger(__name__)

JOB_TYPE = "terrain-view.v1"
IMPLEMENTATION = "geodata"


class GeodataService:
    def __init__(self, catalogue: Catalogue, store: Store, workers: int | None = None):
        self.catalogue = catalogue
        self.store = store
        self.pool = ThreadPoolExecutor(max_workers=workers or int(os.environ.get("GEODATA_WORKERS", "2")))
        self._lock = threading.Lock()
        self._jobs: dict[str, JobState] = {}
        self._inflight: dict[str, Future] = {}  # view_id -> build

    # --- catalogue ---------------------------------------------------------

    def info(self) -> ComponentInfo:
        return ComponentInfo(
            role="geodata", implementation=IMPLEMENTATION, version=__version__,
            contract_version=CONTRACT_VERSION, job_types=[JOB_TYPE],
            capabilities={"view_formats": ["cog", "esri-ascii", "npy"], "tool_versions": tool_versions(),
                          "vertical_datum": ["native"]},
        )

    def datasets(self) -> list[TerrainDataset]:
        return [e.dataset for e in self.catalogue.datasets]

    def select(self, layer: Layer, position: Position) -> tuple[TerrainDataset, str]:
        ds = select_dataset(self.datasets(), layer, position)
        return ds, analysis_crs(ds, position)

    def view(self, view_id: str) -> dict | None:
        return load_view_meta(self.store, view_id)

    # --- jobs --------------------------------------------------------------

    def submit(self, request: JobRequest) -> JobState:
        if request.type != JOB_TYPE:
            raise ValueError(f"unsupported job type {request.type}")
        recipe = TerrainViewRecipe.model_validate(request.inputs.get("recipe"))
        jid = job_id(request, IMPLEMENTATION, __version__)
        with self._lock:
            if jid in self._jobs and self._jobs[jid].status in (JobStatus.queued, JobStatus.running, JobStatus.done):
                return self._jobs[jid]
            state = JobState(job_id=jid, status=JobStatus.queued)
            self._jobs[jid] = state
            fut = self._inflight.get(recipe.view_id)
            if fut is None:
                fut = self.pool.submit(self._build, recipe)
                self._inflight[recipe.view_id] = fut
        started = datetime.now(timezone.utc)
        self._set(jid, status=JobStatus.running)
        fut.add_done_callback(lambda f: self._finish(jid, recipe, f, started))
        return self._jobs[jid]

    def job(self, jid: str) -> JobState | None:
        return self._jobs.get(jid)

    def _build(self, recipe: TerrainViewRecipe) -> dict:
        try:
            return build_view(recipe, self.catalogue, self.store)
        finally:
            with self._lock:
                self._inflight.pop(recipe.view_id, None)

    def _set(self, jid: str, **update) -> None:
        with self._lock:
            cur = self._jobs[jid]
            if cur.status in (JobStatus.done, JobStatus.failed):
                return
            self._jobs[jid] = cur.model_copy(update=update)

    def _finish(self, jid: str, recipe: TerrainViewRecipe, fut: Future, started: datetime) -> None:
        err = fut.exception()
        if err is None:
            meta = fut.result()
            artefact = ArtefactRef.model_validate(meta["artefact"])
            prov = Provenance(
                role="geodata", implementation=IMPLEMENTATION, version=__version__,
                contract_version=CONTRACT_VERSION, parameters={"view_id": recipe.view_id},
                input_ids=meta.get("tiles", []), output_ids=[artefact.id],
                started_at=started, finished_at=datetime.now(timezone.utc),
            )
            result = JobResult(artefacts=[artefact], provenance=prov)
            with self._lock:
                self._jobs[jid] = JobState(job_id=jid, status=JobStatus.done, progress=1.0, result=result)
            return
        if isinstance(err, ViewError):
            error = JobError(code=ErrorCode(err.code), message=str(err))
        elif isinstance(err, ValidationError):
            error = JobError(code=ErrorCode.invalid_input, message=str(err))
        else:
            log.exception("view build failed", exc_info=err)
            error = JobError(code=ErrorCode.internal, message=f"{type(err).__name__}: {err}", retryable=True)
        with self._lock:
            self._jobs[jid] = JobState(job_id=jid, status=JobStatus.failed, error=error)
