"""Shared data contracts for network-sims components. Design: docs/contracts.md."""

from .artefacts import ArtefactKind, ArtefactRef, Band, Provenance, Quantity, RasterMeta
from .cells import Cell, CellId, Estimate, Pattern3GPP, PatternTabulated, Site, Source, Technology
from .geodata import (
    BBox,
    Layer,
    TargetGrid,
    TerrainDataset,
    TerrainInput,
    TerrainViewRecipe,
    TerrainViewRef,
    ViewFormat,
    analysis_crs,
)
from .grid import WGS84, Extent, GridSpec, Position, Window, utm_epsg
from .hashing import bytes_id, canonical_json, content_id
from .jobs import (
    ClaimRequest,
    Completion,
    ComponentInfo,
    ErrorCode,
    Heartbeat,
    JobError,
    JobRequest,
    JobResult,
    JobState,
    JobStatus,
    Lease,
    Priority,
    job_id,
)
from .propagation import GeodataInputs, GridTarget, PointsTarget, PropagationInputs, RadioSource, Receiver
from .version import CONTRACT_VERSION

__all__ = [name for name in dir() if not name.startswith("_")]
