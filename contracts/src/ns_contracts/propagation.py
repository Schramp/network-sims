"""Job type ``propagation.v1``.

Unit of work is a radio source (site position × antenna height × frequency),
not a cell: isotropic path loss is shared by all sectors of a site on one band.
Cells are sent only to adapters that declare ``needs_pattern`` (ray tracers).
"""

from __future__ import annotations

from typing import Annotated, Literal

from pydantic import Field, PositiveFloat, model_validator

from .artefacts import ArtefactRef
from .base import Contract
from .cells import Cell
from .geodata import TerrainViewRef
from .grid import GridSpec, Position, Window
from .jobs import JobRequest, Priority

JOB_TYPE = "propagation.v1"


class RadioSource(Contract):
    site_id: str
    position: Position  # WGS84; the adapter projects it into the grid CRS
    height_agl_m: PositiveFloat  # point value or one draw from the cell estimate
    frequency_mhz: PositiveFloat
    cells: list[Cell] | None = None  # only for adapters with needs_pattern


class Receiver(Contract):
    height_agl_m: PositiveFloat = 1.5


class GridTarget(Contract):
    mode: Literal["grid"] = "grid"
    grid: GridSpec
    window: Window

    @model_validator(mode="after")
    def _check_window(self) -> "GridTarget":
        if not self.grid.contains(self.window):
            raise ValueError("window exceeds grid")
        return self


class PointsTarget(Contract):
    """Points mode (calibration, measurement positions): table artefact, CSV with header ``id,lon,lat``
    (WGS84). The result is a CSV ``id,<quantity>`` in the same order; points beyond max_range_m get nodata."""

    mode: Literal["points"] = "points"
    points: ArtefactRef


Target = Annotated[GridTarget | PointsTarget, Field(discriminator="mode")]


class GeodataInputs(Contract):
    terrain: TerrainViewRef  # bare earth (DTM): ground level for antenna and receiver heights
    surface: TerrainViewRef | None = None  # surface incl. buildings/vegetation (DSM), for profile obstacles
    clutter: TerrainViewRef | None = None
    buildings: TerrainViewRef | None = None
    env_class: TerrainViewRef | None = None


class PropagationInputs(Contract):
    source: RadioSource
    receiver: Receiver = Field(default_factory=Receiver)
    target: Target
    geodata: GeodataInputs
    max_range_m: PositiveFloat = 15_000.0

    @model_validator(mode="after")
    def _check_crs(self) -> "PropagationInputs":
        if isinstance(self.target, GridTarget):
            for name in ("terrain", "clutter", "buildings", "env_class"):
                ref = getattr(self.geodata, name)
                if ref is not None and ref.recipe.extent.crs != self.target.grid.crs:
                    raise ValueError(f"{name} view extent must be in the grid CRS {self.target.grid.crs}")
        return self

    # Coverage (terrain view ⊇ source ± max_range_m) needs a projection and is
    # checked by the orchestrator/runner with the geodata library.


def propagation_request(
    inputs: PropagationInputs,
    options: dict | None = None,
    priority: Priority = Priority.batch,
) -> JobRequest:
    return JobRequest(
        type=JOB_TYPE,
        inputs=inputs.model_dump(mode="json", exclude_none=True),
        options=options or {},
        priority=priority,
    )
