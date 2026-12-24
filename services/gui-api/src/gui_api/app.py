"""gui-api: the only service the browser talks to.

Internal services (orchestrator, results store) stay behind it. Later it sits behind
Caddy + oauth2-proxy and takes the user identity from the proxy headers for the audit log.

    GET  /api/areas                               areas with job counts
    GET  /api/areas/{id}                          status, plan, parameters, operators
    GET  /api/areas/{id}/cells                    cells (index, key, site position, antenna, colour)
    GET  /api/areas/{id}/point?lon&lat&mnc        RSRP of all cells at a position, strongest first
    GET  /api/areas/{id}/tiles/{layer}/{z}/{x}/{y}.png?mnc&cell&db&ov
    PUT  /api/overrides                           link-budget overrides -> id (``ov``)
    GET  /api/overrides/{ov}
    GET  /                                        web UI (static)
"""

from __future__ import annotations

import json
import logging
import os
from functools import lru_cache
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ns_contracts import content_id

from . import __version__
from .data import LINK_BUDGET_FIELDS, AreaStore, PathLossCache
from .tiles import LAYERS, point, render

log = logging.getLogger("gui_api")
STATIC = Path(os.environ.get("GUI_STATIC", Path(__file__).resolve().parents[2] / "static"))


class HttpOrchestrator:
    def __init__(self, url: str):
        self.c = httpx.Client(base_url=url, timeout=60)

    def areas(self) -> list[dict]:
        return self.c.get("/areas").raise_for_status().json()

    def area(self, area_id: str) -> dict:
        r = self.c.get(f"/areas/{area_id}")
        if r.status_code == 404:
            raise KeyError(area_id)
        return r.raise_for_status().json()

    def manifest(self, area_id: str) -> list[dict]:
        return self.c.get(f"/areas/{area_id}/manifest").raise_for_status().json()


class Overrides(BaseModel):
    """Link-budget overrides per cell key: only fields that need no new simulation."""

    area_id: str
    cells: dict[str, dict[str, float]] = Field(default_factory=dict)


def create_app(orch=None, overrides_dir: str | None = None, cache: PathLossCache | None = None) -> FastAPI:
    orch = orch or HttpOrchestrator(os.environ.get("ORCH_URL", "http://orchestrator:8000"))
    areas = AreaStore(orch)
    cache = cache or PathLossCache(int(os.environ.get("GUI_PATHLOSS_CACHE", "1500")))
    ov_dir = Path(overrides_dir or os.environ.get("GUI_OVERRIDES_DIR", "/data/gui/overrides"))
    ov_dir.mkdir(parents=True, exist_ok=True)
    app = FastAPI(title="network-sims gui-api", version=__version__)

    def area_or_404(area_id: str):
        try:
            return areas.get(area_id)
        except KeyError:
            raise HTTPException(404, "unknown area")

    def load_overrides(ov: str | None, area_id: str) -> dict | None:
        if not ov:
            return None
        p = ov_dir / f"{ov.removeprefix('sha256:')}.json"
        if not p.exists():
            raise HTTPException(404, "unknown overrides")
        o = Overrides.model_validate_json(p.read_text())
        if o.area_id != area_id:
            raise HTTPException(422, "overrides belong to another area")
        return o.cells

    @lru_cache(maxsize=4096)
    def tile_cached(area_id: str, complete_key: str, layer: str, z: int, x: int, y: int, mnc: str | None,
                    cell: str | None, db: float, ov: str | None) -> bytes:
        area = areas.get(area_id)
        return render(area, cache, layer, z, x, y, mnc, cell=cell, db=db, overrides=load_overrides(ov, area_id))

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok", "version": __version__}

    @app.get("/api/areas")
    def list_areas() -> list[dict]:
        return orch.areas()

    @app.get("/api/areas/{area_id}")
    def get_area(area_id: str) -> dict:
        a = area_or_404(area_id)
        return {"area_id": a.id, "name": a.name, "plan": a.plan, "params": a.params, "jobs": a.jobs,
                "complete": a.complete, "operators": a.operators, "link_budget_fields": LINK_BUDGET_FIELDS}

    @app.get("/api/areas/{area_id}/cells")
    def cells(area_id: str, ov: str | None = None) -> list[dict]:
        a = area_or_404(area_id)
        ants = a.antennas(load_overrides(ov, area_id))
        return [{
            "index": c.index, "key": c.key, "mnc": c.mnc, "eci": c.cell.id.eci, "site_id": c.cell.site_id,
            "lon": round(c.lon, 7), "lat": round(c.lat, 7), "arfcn": c.cell.arfcn,
            "frequency_mhz": c.cell.frequency_mhz, "height_agl_m": c.antenna.height_agl_m,
            "azimuth_deg": ants[c.index].azimuth_deg, "tilt_deg": ants[c.index].tilt_deg,
            "rs_power_dbm": ants[c.index].rs_power_dbm, "colour": c.colour,
            "simulated": a.sources[c.source].path is not None,
        } for c in a.cells]

    @app.get("/api/areas/{area_id}/point")
    def point_query(area_id: str, lon: float = Query(ge=-180, le=180), lat: float = Query(ge=-90, le=90),
                    mnc: str | None = None, ov: str | None = None) -> dict:
        a = area_or_404(area_id)
        return point(a, cache, lon, lat, mnc, load_overrides(ov, area_id))

    @app.get("/api/areas/{area_id}/tiles/{layer}/{z}/{x}/{y}.png")
    def tile(area_id: str, layer: str, z: int, x: int, y: int, mnc: str | None = None, cell: str | None = None,
             db: float = 6.0, ov: str | None = None) -> Response:
        if layer not in LAYERS:
            raise HTTPException(404, f"layer must be one of {LAYERS}")
        if not (0 <= z <= 22 and 0 <= x < (1 << z) and 0 <= y < (1 << z)):
            raise HTTPException(404, "tile out of range")
        a = area_or_404(area_id)
        # complete areas are immutable: cache freely; incomplete ones change as jobs finish
        key = "complete" if a.complete else str(sum(1 for s in a.sources.values() if s.path))
        try:
            png = tile_cached(area_id, key, layer, z, x, y, mnc, cell, db, ov)
        except KeyError as e:
            raise HTTPException(404, str(e))
        headers = {"Cache-Control": "private, max-age=3600" if a.complete else "no-store"}
        return Response(png, media_type="image/png", headers=headers)

    @app.put("/api/overrides")
    def put_overrides(o: Overrides, request: Request) -> dict:
        a = area_or_404(o.area_id)
        bad = [k for k in o.cells if k not in a.by_key]
        if bad:
            raise HTTPException(422, f"unknown cells: {bad[:5]}")
        fields = {f for v in o.cells.values() for f in v}
        if fields - set(LINK_BUDGET_FIELDS):
            raise HTTPException(422, f"only {LINK_BUDGET_FIELDS} can change without a new simulation; "
                                     f"position, height or band changes need new propagation jobs")
        ov = content_id(o.model_dump(mode="json"))
        (ov_dir / f"{ov.removeprefix('sha256:')}.json").write_text(o.model_dump_json())
        user = request.headers.get("x-forwarded-email", "-")
        log.info("overrides %s for area %s by %s: %d cells", ov, o.area_id, user, len(o.cells))
        return {"ov": ov}

    @app.get("/api/overrides/{ov}")
    def get_overrides(ov: str) -> dict:
        p = ov_dir / f"{ov.removeprefix('sha256:')}.json"
        if not p.exists():
            raise HTTPException(404, "unknown overrides")
        return json.loads(p.read_text())

    if STATIC.is_dir():
        app.mount("/static", StaticFiles(directory=STATIC), name="static")

        @app.get("/")
        def index() -> FileResponse:
            return FileResponse(STATIC / "index.html")

    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    uvicorn.run(create_app(), host="0.0.0.0", port=8000, workers=1)


if __name__ == "__main__":
    main()
