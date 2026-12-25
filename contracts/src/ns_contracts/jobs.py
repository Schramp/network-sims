"""Job envelope shared by every component, component /info, and the work queue."""

from __future__ import annotations

from datetime import datetime
from enum import Enum
from typing import Any, Literal

from pydantic import Field, PositiveInt

from .artefacts import ArtefactRef, Provenance
from .base import Contract
from .geodata import TerrainInput
from .hashing import ID_PATTERN, content_id


class Priority(str, Enum):
    interactive = "interactive"
    batch = "batch"


class JobRequest(Contract):
    type: str = Field(description="job type, e.g. propagation.v1")
    inputs: dict[str, Any]
    options: dict[str, Any] = Field(default_factory=dict)
    priority: Priority = Priority.batch
    label: str | None = Field(default=None, max_length=200,
                              description="human-readable name; like priority not part of the job id")


def job_id(request: JobRequest, implementation: str, version: str) -> str:
    """Content id of a job: same inputs + same implementation version → same id.

    Priority and label are excluded: they change scheduling and naming, not the result.
    """
    return content_id(
        {
            "type": request.type,
            "inputs": request.inputs,
            "options": request.options,
            "implementation": implementation,
            "version": version,
        }
    )


class JobStatus(str, Enum):
    queued = "queued"
    running = "running"
    done = "done"
    failed = "failed"
    cancelled = "cancelled"


class ErrorCode(str, Enum):
    invalid_input = "invalid_input"
    unsupported_option = "unsupported_option"
    input_unavailable = "input_unavailable"
    out_of_area = "out_of_area"
    internal = "internal"


class JobError(Contract):
    code: ErrorCode
    message: str
    retryable: bool = False


class JobResult(Contract):
    artefacts: list[ArtefactRef]
    provenance: Provenance


class JobState(Contract):
    job_id: str = Field(pattern=ID_PATTERN)
    status: JobStatus
    progress: float = Field(default=0.0, ge=0.0, le=1.0)
    result: JobResult | None = None
    error: JobError | None = None


class ComponentInfo(Contract):
    """GET /info of every component."""

    role: str = Field(description="e.g. propagation, network-behaviour, lr-engine, geodata")
    implementation: str = Field(description="e.g. crc-covlib, signal-server")
    version: str
    contract_version: str
    job_types: list[str]
    capabilities: dict[str, Any] = Field(default_factory=dict)
    options_schema: dict[str, Any] = Field(default_factory=dict, description="JSON Schema of `options`")
    terrain_inputs: list[TerrainInput] = Field(default_factory=list)
    needs_pattern: bool = False
    cpu_per_job: float = Field(default=1.0, gt=0)
    memory_mb_per_job: PositiveInt = 1024
    gpu: bool = False


# --- work queue (orchestrator, PostgreSQL-backed; workers pull) ---------------


class ClaimRequest(Contract):
    worker_id: str
    job_types: list[str]
    implementation: str
    version: str
    max_jobs: PositiveInt = 1
    view_ids_cached: list[str] = Field(default_factory=list, description="hint: prefer jobs using these views")


class Lease(Contract):
    job_id: str = Field(pattern=ID_PATTERN)
    lease_id: str
    expires_at: datetime
    attempt: PositiveInt
    request: JobRequest


class Heartbeat(Contract):
    lease_id: str
    progress: float = Field(default=0.0, ge=0.0, le=1.0)


class Completion(Contract):
    lease_id: str
    outcome: Literal["done", "failed"]
    result: JobResult | None = None
    error: JobError | None = None
