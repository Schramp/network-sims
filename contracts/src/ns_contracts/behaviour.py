"""Network behaviour: statistics / usage profiles, hypotheses, evidence and job types.

Design: docs/components/network-behaviour-mc.md. Job types ``network-behaviour.map.v1``
(P(serving cell | x) as a categorical raster) and ``network-behaviour.likelihood.v1``
(P(E | H) per hypothesis and per parameter draw).

All location-independent parameters are priors (:mod:`ns_contracts.priors`); a profile is
embedded in the job inputs, so the job id covers every number used.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal, Union

from pydantic import Field, PositiveFloat, PositiveInt, model_validator

from .base import Contract
from .cells import CellId
from .geodata import BBox
from .grid import Position
from .priors import Prior

MAP_JOB_TYPE = "network-behaviour.map.v1"
LIKELIHOOD_JOB_TYPE = "network-behaviour.likelihood.v1"


# --- statistics profile -------------------------------------------------------------------------

class Shadowing(Contract):
    sigma_db: Prior  # location variability of RSRP around the model mean
    site_correlation: Prior  # correlation of shadowing between different sites
    band_correlation: Prior  # correlation between radio sources of one site (different bands / heights)
    decorrelation_m: Prior  # spatial decorrelation distance (used from v1: correlated fields)
    temporal_sigma_db: Prior  # fluctuation at a fixed position over time (people, doors, body)


class ModelStats(Contract):
    """Statistics of one propagation model (implementation + model option)."""

    label: str = Field(description="e.g. crc-covlib:LONGLEY_RICE; matched against AreaModel.model")
    weight: float = Field(gt=0, description="ensemble weight (renormalised over the models present)")
    bias_db: Prior  # measured minus predicted RSRP


class IdleLayer(Contract):
    """One frequency layer (a band: one or more ARFCN ranges) for idle-mode reselection (TS 36.304)."""

    name: str
    arfcn_ranges: list[tuple[int, int]] = Field(min_length=1, description="inclusive [first, last] ranges")
    priority: Prior  # cellReselectionPriority (higher = preferred)
    q_rxlevmin_dbm: Prior
    thresh_x_high_db: Prior  # Srxlev a higher-priority layer cell must exceed
    thresh_x_low_db: Prior  # Srxlev a lower-priority layer cell must exceed
    q_offset_freq_db: Prior | None = None


class IdleRules(Contract):
    layers: list[IdleLayer] = Field(min_length=1)
    q_hyst_db: Prior
    thresh_serving_low_db: Prior
    s_intrasearch_db: Prior  # measure intra-frequency neighbours only when Srxlev <= this
    s_nonintrasearch_db: Prior  # measure equal / lower priority layers only when Srxlev <= this
    t_reselection_s: Prior
    reset_rate_per_h: Prior = Field(
        description="rate of fresh cell selections (connection release with redirection, loss of service): "
                    "makes the long-dwell chain forget its start")


class ConnectedRules(Contract):
    a3_offset_db: Prior
    hysteresis_db: Prior
    time_to_trigger_s: Prior
    preferred_layer: Prior  # categorical over layer names, "none" = no steering
    a4_threshold_dbm: Prior  # steering to the preferred layer when its best cell exceeds this
    inactivity_timer_s: Prior


class StatisticsProfile(Contract):
    name: str
    calibration: Literal["literature-priors", "calibrated"] = "literature-priors"
    valid_from: datetime | None = None
    valid_to: datetime | None = None
    shadowing: Shadowing
    models: list[ModelStats] = Field(min_length=1)
    idle: IdleRules
    connected: ConnectedRules
    device_offset_db: Prior
    epsilon: Prior  # unexplained floor: P = (1 - ε) P_rules + ε / n_cells
    notes: str | None = None


class UsageProfile(Contract):
    """Traffic model of a usage profile (network-behaviour.md, "Usage profile and RRC state")."""

    name: str
    burst_rate_per_h: Prior  # data bursts incl. keep-alives
    burst_duration_s: Prior
    keepalive_interval_s: Prior | None = None
    record_delay_s: Prior  # τ: connection set-up to recorded moment (call / SMS start records)


# --- hypotheses and evidence --------------------------------------------------------------------

class PointLocation(Contract):
    kind: Literal["point"] = "point"
    position: Position
    sigma_m: PositiveFloat = Field(description="positional uncertainty, 1-sigma (Gaussian)")


class AreaLocation(Contract):
    kind: Literal["area"] = "area"
    polygon: list[Position] = Field(min_length=3, description="outer ring, WGS84; uniform density inside")


class StaticDynamics(Contract):
    kind: Literal["static"] = "static"


class SemiStaticDynamics(Contract):
    kind: Literal["semi_static"] = "semi_static"
    dwell_s: Prior
    radius_m: Prior


class TrajectoryPoint(Contract):
    t: datetime
    position: Position


class TrajectoryVariant(Contract):
    weight: float = Field(gt=0)
    points: list[TrajectoryPoint] = Field(min_length=2)
    lateral_sigma_m: float = Field(default=0.0, ge=0)


class Trajectory(Contract):
    variants: list[TrajectoryVariant] = Field(min_length=1)
    time_offset_s: Prior | None = None


class MovingDynamics(Contract):
    kind: Literal["moving"] = "moving"
    trajectory: Trajectory


Location = Annotated[Union[PointLocation, AreaLocation], Field(discriminator="kind")]
Dynamics = Annotated[Union[StaticDynamics, SemiStaticDynamics, MovingDynamics], Field(discriminator="kind")]


class Hypothesis(Contract):
    id: str
    label: str | None = None
    location: Location | None = None  # None only for moving hypotheses (the trajectory is the location)
    dynamics: Dynamics = Field(default_factory=StaticDynamics)
    time_from: datetime | None = None
    time_to: datetime | None = None
    usage: UsageProfile | None = None  # overrides the job's usage profile

    @model_validator(mode="after")
    def _location(self) -> "Hypothesis":
        if self.location is None and not isinstance(self.dynamics, MovingDynamics):
            raise ValueError("location is required unless the dynamics are 'moving'")
        return self


RecordType = Literal["voice_start", "voice_end", "sms", "data"]


class EvidenceRecord(Contract):
    cell: CellId
    t: datetime | None = None
    record_type: RecordType | None = None  # None: mixture over the usage profile


class Evidence(Contract):
    records: list[EvidenceRecord] = Field(min_length=1)


# --- jobs ---------------------------------------------------------------------------------------

class AreaModel(Contract):
    """A finished area (path loss per radio source) computed with one propagation model."""

    area_id: str
    model: str = Field(description="label of the model in StatisticsProfile.models")


class Sampling(Contract):
    outer_draws: PositiveInt = 20  # parameter draws θ_s (stored: sensitivity analysis)
    inner_draws: PositiveInt = 10  # shadowing / fluctuation realisations per θ_s
    chain_steps: PositiveInt = 120  # idle chain steps after burn-in
    burn_in: int = Field(default=30, ge=0)
    step_s: PositiveFloat = 1.28  # one idle measurement period (DRX cycle)
    snapshots: PositiveInt = 16  # idle states per chain from which connection set-ups start
    connected_step_s: PositiveFloat = 0.2  # connected-mode measurement step
    connected_steps: PositiveInt = 100  # long-connection chain length (connected regime)
    prune_db: PositiveFloat = 30.0  # candidate cells within this of the best mean RSRP
    seed: int = 0


class BehaviourMapInputs(Contract):
    areas: list[AreaModel] = Field(min_length=1)
    mcc: str = Field(pattern=r"^\d{3}$")
    mnc: str = Field(pattern=r"^\d{2,3}$")
    profile: StatisticsProfile
    usage: UsageProfile
    record_type: RecordType | None = None
    pixel_size_m: PositiveFloat = 50.0
    bbox: BBox | None = None  # default: the area's extent
    top_k: PositiveInt = 8
    sampling: Sampling = Field(default_factory=Sampling)


class LikelihoodInputs(Contract):
    areas: list[AreaModel] = Field(min_length=1)
    profile: StatisticsProfile
    usage: UsageProfile
    evidence: Evidence
    hypotheses: list[Hypothesis] = Field(min_length=1)
    pixel_size_m: PositiveFloat = 25.0
    sampling: Sampling = Field(default_factory=lambda: Sampling(outer_draws=200, inner_draws=50))

    @model_validator(mode="after")
    def _one_operator(self) -> "LikelihoodInputs":
        ops = {(r.cell.mcc, r.cell.mnc) for r in self.evidence.records}
        if len(ops) != 1:
            raise ValueError("all records must belong to one operator (the subscriber's)")
        ids = [h.id for h in self.hypotheses]
        if len(set(ids)) != len(ids):
            raise ValueError("hypothesis ids must be unique")
        return self
