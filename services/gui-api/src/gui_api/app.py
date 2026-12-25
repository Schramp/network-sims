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
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from ns_contracts import content_id

from . import __version__
from .behaviour import P_LAYERS, BehaviourStore
from .behaviour import STYLE_VERSION as P_STYLE_VERSION
from .behaviour import etag as p_etag
from .data import LINK_BUDGET_FIELDS, AreaStore, PathLossCache
from .tiles import LAYERS, STYLE_VERSION, TileEngine, point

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

    def jobs(self, type_: str, status: str = "done", limit: int = 200) -> list[dict]:
        return self.c.get("/queue/jobs", params={"type": type_, "status": status, "limit": limit,
                                                 "with_request": True}).raise_for_status().json()

    def job(self, job_id: str) -> dict:
        r = self.c.get(f"/queue/jobs/{job_id}")
        if r.status_code == 404:
            raise KeyError(job_id)
        return r.raise_for_status().json()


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
    engine = TileEngine(cache, composites=int(os.environ.get("GUI_COMPOSITE_CACHE", "800")))
    behaviour = BehaviourStore(orch)
    app = FastAPI(title="network-sims gui-api", version=__version__)

    def map_or_404(job_id: str):
        try:
            return behaviour.get(job_id)
        except (KeyError, LookupError, StopIteration) as e:
            raise HTTPException(404, f"no network-behaviour map for job {job_id}: {e}")

    @app.get("/api/behaviour")
    def behaviour_maps(area: str | None = None) -> list[dict]:
        """Finished network-behaviour map jobs (newest first), optionally only those using an area."""
        out = []
        for j in orch.jobs("network-behaviour.map.v1"):
            inp = (j.get("request") or {}).get("inputs", {})
            areas_ = [a.get("area_id") for a in inp.get("areas", [])]
            if area and area not in areas_:
                continue
            models = [a.get("model") for a in inp.get("areas", [])]
            usage = (inp.get("usage") or {}).get("name")
            auto = f"{inp.get('mcc')}-{inp.get('mnc')} · {usage} · {inp.get('record_type') or 'any record'}" \
                   f" · {inp.get('pixel_size_m', 50)} m · {j['job_id'][7:15]}"
            out.append({"job_id": j["job_id"], "label": j.get("label") or auto, "named": bool(j.get("label")),
                        "mcc": inp.get("mcc"), "mnc": inp.get("mnc"), "usage": usage,
                        "record_type": inp.get("record_type"), "models": models,
                        "pixel_size_m": inp.get("pixel_size_m"), "updated_at": j.get("updated_at")})
        return out

    @app.get("/api/behaviour/{job_id}")
    def behaviour_info(job_id: str) -> dict:
        return {**map_or_404(job_id).info(), "style_version": P_STYLE_VERSION}

    @app.get("/api/behaviour/{job_id}/point")
    def behaviour_point(job_id: str, lon: float = Query(ge=-180, le=180), lat: float = Query(ge=-90, le=90)) -> dict:
        return map_or_404(job_id).point(lon, lat)

    @app.get("/api/behaviour/{job_id}/tiles/{layer}/{z}/{x}/{y}.png")
    def behaviour_tile(job_id: str, layer: str, z: int, x: int, y: int, request: Request,
                       cell: str | None = None) -> Response:
        if layer not in P_LAYERS:
            raise HTTPException(404, f"layer must be one of {P_LAYERS}")
        if not (0 <= z <= 22 and 0 <= x < (1 << z) and 0 <= y < (1 << z)):
            raise HTTPException(404, "tile out of range")
        bm = map_or_404(job_id)
        tag = '"%s"' % p_etag(job_id, layer, z, x, y, cell if layer == "pcell" else None)
        cc = "private, max-age=86400, immutable"  # job results never change
        if request.headers.get("if-none-match") == tag:
            return Response(status_code=304, headers={"ETag": tag, "Cache-Control": cc})
        try:
            png = bm.tile(layer, z, x, y, cell)
        except KeyError as e:
            raise HTTPException(404, str(e))
        return Response(png, media_type="image/png", headers={"ETag": tag, "Cache-Control": cc})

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
                "complete": a.complete, "operators": a.operators, "link_budget_fields": LINK_BUDGET_FIELDS,
                "style_version": STYLE_VERSION}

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
                    mnc: str | None = None, ov: str | None = None, limit: int = Query(15, ge=1, le=2000)) -> dict:
        a = area_or_404(area_id)
        return point(a, cache, lon, lat, mnc, load_overrides(ov, area_id), limit=limit)

    @app.get("/api/areas/{area_id}/tiles/{layer}/{z}/{x}/{y}.png")
    def tile(area_id: str, layer: str, z: int, x: int, y: int, request: Request, mnc: str | None = None,
             cell: str | None = None, db: float = 6.0, ov: str | None = None) -> Response:
        if layer not in LAYERS:
            raise HTTPException(404, f"layer must be one of {LAYERS}")
        if not (0 <= z <= 22 and 0 <= x < (1 << z) and 0 <= y < (1 << z)):
            raise HTTPException(404, "tile out of range")
        a = area_or_404(area_id)
        overrides = load_overrides(ov, area_id)
        try:
            etag = '"%s"' % engine.key(a, layer, z, x, y, mnc, cell, db, overrides)[1]
            # complete areas never change for a given key; running ones are revalidated (304 if unchanged)
            cc = "private, max-age=86400, immutable" if a.complete else "private, no-cache"
            if request.headers.get("if-none-match") == etag:
                return Response(status_code=304, headers={"ETag": etag, "Cache-Control": cc})
            _, png = engine.png(a, layer, z, x, y, mnc, cell=cell, db=db, overrides=overrides)
        except KeyError as e:
            raise HTTPException(404, str(e))
        return Response(png, media_type="image/png", headers={"ETag": etag, "Cache-Control": cc})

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

        @app.get("/manual.html")
        def manual() -> FileResponse:
            return FileResponse(STATIC / "manual.html")

    return app


def main() -> None:
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    uvicorn.run(create_app(), host="0.0.0.0", port=8000, workers=1)


if __name__ == "__main__":
    main()
