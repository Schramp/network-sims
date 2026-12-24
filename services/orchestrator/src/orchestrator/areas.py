"""Area simulation: one request (cells of an area) -> one propagation job per radio source.

Radio source = (site, antenna height, frequency): isotropic path loss does not depend on
azimuth, tilt or power, so the sectors of a site on one carrier share one job ("sectors
merged"). Operators sharing a mast keep separate jobs (own position and height).

Jobs are independent of the area: each job's grid is the window around its own site
(site ± range), snapped to the lattice of the analysis CRS. The job id therefore depends
only on source, terrain view, model options, pixel size and range, and is the same in
every area, cell list or case containing that source. Windows of different jobs line up
pixel for pixel on the lattice, so area composites need no resampling.
"""

from __future__ import annotations

from typing import Any, Callable

from pydantic import BaseModel, Field, PositiveFloat
from pyproj import Transformer

from ns_contracts.grid import WGS84
from ns_contracts import (
    Cell,
    ComponentInfo,
    Extent,
    GeodataInputs,
    GridSpec,
    GridTarget,
    JobRequest,
    Position,
    Priority,
    PropagationInputs,
    RadioSource,
    Receiver,
    Site,
    TerrainDataset,
    TerrainViewRef,
    Window,
    content_id,
)
from ns_contracts.propagation import propagation_request


class AreaRequest(BaseModel):
    name: str
    sites: list[Site]
    cells: list[Cell] = Field(min_length=1)
    implementation: str
    version: str | None = None  # default: newest registered version
    pixel_size_m: PositiveFloat = 25.0
    max_range_m: PositiveFloat = 5_000.0
    receiver_height_m: PositiveFloat = 1.5
    options: dict[str, Any] = Field(default_factory=dict)
    priority: Priority = Priority.batch


class PlannedJob(BaseModel):
    source: dict[str, Any]
    cells: list[Cell]
    request: JobRequest


class AreaPlan(BaseModel):
    area_id: str
    dataset: TerrainDataset
    analysis_crs: str
    grid: GridSpec
    implementation: str
    version: str
    jobs: list[PlannedJob]

    def summary(self) -> dict:
        return {
            "area_id": self.area_id, "dataset": self.dataset.id, "analysis_crs": self.analysis_crs,
            "grid": self.grid.model_dump(), "implementation": self.implementation, "version": self.version,
            "jobs": len(self.jobs), "cells": sum(len(j.cells) for j in self.jobs),
        }


def source_key(position: Position) -> str:
    """Site label used inside the job: derived from the position, so the job id does not depend on how a
    cell list names its sites (path loss does not). The real site id stays in the area manifest."""
    return f"pos:{position.lon:.7f},{position.lat:.7f}"


def source_grid(crs: str, x: float, y: float, range_m: float, pixel_size_m: float) -> GridSpec:
    """Lattice-snapped grid covering a source's range: depends on the source, never on the area."""
    return GridSpec.covering(crs, x - range_m, y - range_m, x + range_m, y + range_m, pixel_size_m)


def area_id(req: AreaRequest, job_ids: list[str]) -> str:
    """Request + planned jobs: a change in planning (grids, recipes, versions) gives a new area."""
    return content_id({"request": req.model_dump(mode="json", exclude={"priority"}), "jobs": sorted(job_ids)})


def plan_area(
    req: AreaRequest,
    info: ComponentInfo,
    select: Callable[[str, Position], tuple[TerrainDataset, str]],
    tool_versions: dict[str, str],
) -> AreaPlan:
    """Build all propagation jobs for an area.

    ``select(layer, position)`` returns (dataset, analysis CRS) from the geodata service.
    """
    needed = [t for t in info.terrain_inputs if t.needed_for(req.options)]
    terrain = next((t for t in needed if t.role == "terrain"), None)
    if terrain is None:
        raise ValueError(f"{info.implementation} declares no terrain input")
    if info.needs_pattern:
        raise NotImplementedError("adapters that need the antenna pattern (one job per cell) not supported yet")
    sites = {s.id: s for s in req.sites}
    missing = {c.site_id for c in req.cells} - set(sites)
    if missing:
        raise ValueError(f"cells refer to unknown sites: {sorted(missing)[:5]}")

    lon = sum(s.position.lon for s in sites.values()) / len(sites)
    lat = sum(s.position.lat for s in sites.values()) / len(sites)
    centre = Position(lon=lon, lat=lat)
    dataset, crs = select(terrain.layer.value, centre)  # the terrain dataset fixes the analysis CRS
    datasets = {t.role: (dataset if t is terrain else select(t.layer.value, centre)[0]) for t in needed}
    to_crs = Transformer.from_crs(WGS84, crs, always_xy=True)
    xy = {sid: to_crs.transform(s.position.lon, s.position.lat) for sid, s in sites.items()}

    used = {c.site_id for c in req.cells}
    r = req.max_range_m
    grid = GridSpec.covering(
        crs,
        min(xy[s][0] for s in used) - r, min(xy[s][1] for s in used) - r,
        max(xy[s][0] for s in used) + r, max(xy[s][1] for s in used) + r,
        req.pixel_size_m,
    )

    groups: dict[tuple, list[Cell]] = {}
    for c in req.cells:
        key = (c.site_id, round(c.height_agl_m.value, 2), round(c.frequency_mhz, 3))
        groups.setdefault(key, []).append(c)

    jobs = []
    for (site_id, height, freq), cells in sorted(groups.items()):
        x, y = xy[site_id]
        extent = Extent.around(crs, x, y, r)
        views = {t.role: TerrainViewRef.for_recipe(t.recipe_for(datasets[t.role], extent, tool_versions=tool_versions))
                 for t in needed}
        job_grid = source_grid(crs, x, y, r, req.pixel_size_m)
        inputs = PropagationInputs(
            source=RadioSource(site_id=source_key(sites[site_id].position), position=sites[site_id].position,
                               height_agl_m=height,
                               frequency_mhz=freq),
            receiver=Receiver(height_agl_m=req.receiver_height_m),
            target=GridTarget(grid=job_grid, window=Window(col_off=0, row_off=0, width=job_grid.width,
                                                           height=job_grid.height)),
            geodata=GeodataInputs(**views),
            max_range_m=r,
        )
        jobs.append(PlannedJob(
            source={"site_id": site_id, "x": x, "y": y, "height_agl_m": height, "frequency_mhz": freq},
            cells=cells,
            request=propagation_request(inputs, options=req.options, priority=req.priority),
        ))
    from ns_contracts import job_id

    ids = [job_id(j.request, info.implementation, info.version) for j in jobs]
    return AreaPlan(area_id=area_id(req, ids), dataset=dataset, analysis_crs=crs, grid=grid,
                    implementation=info.implementation, version=info.version, jobs=jobs)


class HttpGeodata:
    """Dataset choice and tool versions from the geodata service."""

    def __init__(self, url: str):
        self.url = url

    def select(self, layer: str, position: Position) -> tuple[TerrainDataset, str]:
        import httpx

        r = httpx.get(f"{self.url}/datasets/select", params={"layer": layer, "lon": position.lon, "lat": position.lat},
                      timeout=30)
        if r.status_code == 404:
            raise ValueError(f"no {layer} dataset covers the area")
        r.raise_for_status()
        d = r.json()
        return TerrainDataset.model_validate(d["dataset"]), d["analysis_crs"]

    def tool_versions(self) -> dict[str, str]:
        import httpx

        return httpx.get(f"{self.url}/info", timeout=30).raise_for_status().json()["capabilities"]["tool_versions"]
