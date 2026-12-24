"""Artefact references, raster metadata and provenance."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any

from pydantic import Field, NonNegativeInt

from .base import Contract
from .grid import GridSpec, Window
from .hashing import ID_PATTERN


class ArtefactKind(str, Enum):
    raster = "raster"
    terrain_view = "terrain_view"
    scene = "scene"
    table = "table"
    profile = "profile"
    report = "report"


class ArtefactRef(Contract):
    """Immutable stored object, addressed by the hash of its bytes."""

    id: str = Field(pattern=ID_PATTERN)
    uri: str
    media_type: str
    bytes: NonNegativeInt | None = None
    kind: ArtefactKind


class Quantity(str, Enum):
    path_loss_db = "path_loss_db"  # isotropic, antenna not applied
    rx_power_dbm = "rx_power_dbm"  # antenna and power applied
    sigma_db = "sigma_db"
    probability = "probability"
    log10_lr = "log10_lr"
    elevation_m = "elevation_m"
    env_class = "env_class"


class Band(Contract):
    quantity: Quantity
    unit: str
    nodata: float | None = None
    description: str | None = None


class Provenance(Contract):
    role: str
    implementation: str
    version: str
    image_digest: str | None = None
    contract_version: str
    parameters: dict[str, Any] = Field(default_factory=dict)
    input_ids: list[str] = Field(default_factory=list)
    output_ids: list[str] = Field(default_factory=list)
    started_at: datetime
    finished_at: datetime
    host_class: str | None = None  # e.g. "do:s-8vcpu-16gb", "local"


class RasterMeta(Contract):
    """Metadata stored next to every raster artefact. Rasters are Float32 COG."""

    grid: GridSpec
    window: Window
    bands: list[Band] = Field(min_length=1)
    provenance: Provenance | None = None
