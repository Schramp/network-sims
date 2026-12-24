"""REST API of the geodata service (common component endpoints + catalogue + views)."""

from __future__ import annotations

import os

from fastapi import FastAPI, HTTPException, Query
from fastapi import Path as PathParam
from fastapi.responses import FileResponse
from pydantic import ValidationError

from ns_contracts import ComponentInfo, JobRequest, JobState, Layer, Position, TerrainDataset, ViewFormat
from ns_contracts.hashing import ID_PATTERN

from .config import Catalogue
from .service import GeodataService
from ns_store import store_from_env
from .views import view_keys


def create_app(service: GeodataService | None = None) -> FastAPI:
    if service is None:
        catalogue = Catalogue.load(os.environ.get("GEODATA_CATALOGUE", "/etc/network-sims/datasets.yaml"))
        service = GeodataService(catalogue, store_from_env())
    app = FastAPI(title="network-sims geodata", version=service.info().version)
    app.state.service = service

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}

    @app.get("/info", response_model=ComponentInfo)
    def info() -> ComponentInfo:
        return service.info()

    @app.get("/datasets", response_model=list[TerrainDataset])
    def datasets() -> list[TerrainDataset]:
        return service.datasets()

    @app.get("/datasets/select")
    def select(layer: Layer, lon: float = Query(ge=-180, le=180), lat: float = Query(ge=-90, le=90)) -> dict:
        """Dataset to use for ``layer`` at a position, and the analysis CRS that follows from it."""
        try:
            ds, crs = service.select(layer, Position(lon=lon, lat=lat))
        except LookupError as e:
            raise HTTPException(404, str(e))
        return {"dataset": ds, "analysis_crs": crs}

    @app.post("/jobs", response_model=JobState, status_code=202)
    def submit(request: JobRequest) -> JobState:
        try:
            return service.submit(request)
        except (ValueError, ValidationError) as e:
            raise HTTPException(422, str(e))

    @app.get("/jobs/{job_id}", response_model=JobState)
    def job(job_id: str) -> JobState:
        state = service.job(job_id)
        if state is None:
            raise HTTPException(404, "unknown job")
        return state

    @app.get("/views/{view_id}")
    def view(view_id: str = PathParam(pattern=ID_PATTERN)) -> dict:
        meta = service.view(view_id)
        if meta is None:
            raise HTTPException(404, "view not built")
        return meta

    @app.get("/views/{view_id}/data")
    def view_data(view_id: str = PathParam(pattern=ID_PATTERN)):
        """Download the view bytes (convenience for local stores; runners normally read the bucket)."""
        meta = service.view(view_id)
        if meta is None:
            raise HTTPException(404, "view not built")
        key, _ = view_keys(view_id, ViewFormat(meta["recipe"]["format"]))
        return FileResponse(service.store.local_path(key), media_type=meta["artefact"]["media_type"])

    return app
